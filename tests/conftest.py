from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Awaitable, Callable, Container, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx2
import pytest
from anyio.from_thread import BlockingPortal, start_blocking_portal
from mcp.types import CallToolResult
from mcp_plinth import ROOT, LocalFiles, Server, ToolError, use_files
from mcp_plinth.testing import Session, connect
from spec import undeclared

from gitea_mcp import GiteaClient, Settings
from gitea_mcp.config import set_allow_public
from gitea_mcp.server import build, server

# The tests create and delete data, and the environment may name a live server. So only tests/.env says
# where they go, and the server's own client, which reads the environment, finds nothing. The limit of
# a <brief> is in the schemas, so it has to go before they are built.
for _name in [name for name in os.environ if name.lower() in {*Settings.model_fields, "mcp_brief_max"}]:
    del os.environ[_name]

# All tests see the schemas of a server without --allow-public; the calls follow the flag of the moment.
build()

TESTS_DIR = Path(__file__).parent
ENV_FILE = TESTS_DIR / ".env"

ADMIN_USER = "testadmin"
ADMIN_PASS = "testadmin1234"


def _read_env_file() -> dict[str, str]:
    if not ENV_FILE.exists():
        return {}
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


TEST_GITEA = _read_env_file()


@pytest.hookimpl(trylast=True)  # after pytest's own -m deselection prunes items
def pytest_collection_modifyitems(config, items):
    # Selected integration tests with no instance must fail, not skip to false green.
    selected = [it for it in items if it.get_closest_marker("integration")]
    missing = [n for n in ("GITEA_URL", "GITEA_TOKEN") if not TEST_GITEA.get(n)]
    if selected and missing:
        raise pytest.UsageError(
            f"{len(selected)} integration test(s) selected but {missing} not set in {ENV_FILE}. "
            "Run `npm run gitea:up` first."
        )


class Crash(Exception):
    """The agent got a traceback."""


class AgentSimulator:
    """Calls operations through an MCP session, as an agent does.

    A refused call raises ToolError with the message, a broken one Crash with the traceback.
    """

    def __init__(self, portal: BlockingPortal, session: Session) -> None:
        self._portal = portal
        self._session = session

    def outcome(self, group: str, operation: str, /, **params: Any) -> CallToolResult:
        """The answer as it is, a failed one too."""
        if group == ROOT.name:
            return self._portal.call(self._session.client.call_tool, operation, params)
        arguments = {"operation": operation, "params": params}
        return self._portal.call(self._session.client.call_tool, group, arguments)

    def _answer(self, call: Callable[..., Awaitable[str]], *args: Any) -> str:
        try:
            return self._portal.call(call, *args)
        except ToolError as exc:
            if str(exc).startswith("Traceback "):
                raise Crash(str(exc)) from None
            raise

    def text(self, group: str, operation: str, /, **params: Any) -> str:
        if group == ROOT.name:
            return self._answer(self._session.tool, operation, params)
        return self._answer(self._session.call, group, operation, params)

    def op(self, group: str, operation: str, /, **params: Any) -> Any:
        """The parsed result of an operation, called in the group that the test expects."""
        return json.loads(self.text(group, operation, **params))

    def schema(self, group: str, operation: str) -> dict[str, Any]:
        """What the agent sees of the inputs."""
        if group != ROOT.name:
            return self.op(group, "schema", op=operation)
        tools = self._portal.call(self._session.client.list_tools).tools
        return next(tool.input_schema for tool in tools if tool.name == operation)


@contextmanager
def agent_session(client: GiteaClient, server: Server[Any] = server) -> Iterator[AgentSimulator]:
    """An agent whose session lives in a background event loop, so that tests stay synchronous.

    Whatever the test looks at, every request of the server has to be one that Gitea's spec declares.
    """
    problems: list[str] = []
    redirects: set[httpx2.URL] = set()

    def check(request: httpx2.Request) -> None:
        # Where Gitea redirects to is its own matter.
        if request.url not in redirects:
            problems.extend(undeclared(request))

    def follow(response: httpx2.Response) -> None:
        if response.has_redirect_location:
            redirects.add(response.request.url.join(response.headers["location"]))

    client._http.event_hooks["request"].append(check)
    client._http.event_hooks["response"].append(follow)
    with (
        start_blocking_portal() as portal,
        portal.wrap_async_context_manager(connect(server, client)) as session,
    ):
        yield AgentSimulator(portal, session)
    assert not problems, "\n".join(problems)


def mock_client(handler: Callable[[httpx2.Request], httpx2.Response]) -> GiteaClient:
    """A client whose requests go to `handler` instead of the network."""
    settings = Settings(gitea_url="https://gitea.example.com", gitea_token="test-token")
    return GiteaClient(settings=settings, transport=httpx2.MockTransport(handler))


def file_text(agent: AgentSimulator, **where: Any) -> str:
    """The content of a file of a repository."""
    answer = agent.op("gitea_read", "RepoGetRawFileOrLFS", **where)
    return Path.from_uri(answer["file"]).read_bytes().decode()


def merge(agent: AgentSimulator, group: str, operation: str, **params: Any) -> str | None:
    """The error of a merge, or None. Gitea returns 405 while it is still checking mergeability, after every push."""
    deadline = time.monotonic() + 30
    while True:
        answer = agent.outcome(group, operation, do="merge", **params)
        text = answer.content[0].text
        if "Please try again later" not in text or time.monotonic() > deadline:
            return text if answer.is_error else None
        time.sleep(0.2)


def wait_for_workflow_run(agent: AgentSimulator, seen: Container[int] = (), **repo: str) -> dict[str, Any]:
    """The newest run of a repository that is not among `seen`; Gitea queues a workflow before its run is visible."""
    deadline = time.monotonic() + 20
    while True:
        runs = agent.op("gitea_read", "GetWorkflowRuns", **repo)["items"]
        if new := [run for run in runs if run["id"] not in seen]:
            return new[0]
        assert time.monotonic() < deadline, f"no new run in {repo}"
        time.sleep(0.2)


def upload_generic_package(
    name: str,
    version: str,
    filename: str,
    content: bytes,
) -> None:
    """Gitea takes packages outside /api/v1, so no operation does it."""
    r = httpx2.put(
        f"{TEST_GITEA['GITEA_URL']}/api/packages/{ADMIN_USER}/generic/"
        f"{name}/{version}/{filename}",
        headers={"Authorization": f"token {TEST_GITEA['GITEA_TOKEN']}"},
        content=content,
        timeout=30.0,
    )
    r.raise_for_status()


def in_container(*command: str, stdin: str = "") -> str:
    compose = ["docker", "compose", "-f", str(TESTS_DIR / "docker-compose.yml"), "exec", "-T", "-u", "git"]
    command = (*compose, "gitea", *command)
    return subprocess.run(command, input=stdin, check=True, stdout=subprocess.PIPE, text=True).stdout


def sql(statements: str) -> list[str]:
    script = f".timeout 10000\n.bail on\n{statements}"
    return in_container("sqlite3", "/data/gitea/gitea.db", stdin=script).splitlines()


def plant_bare_repo(owner: str, name: str) -> None:
    """Create an unadopted repo: a bare repository on disk with no database row, which the API cannot make."""
    in_container("git", "init", "--bare", "--quiet", f"/data/git/repositories/{owner}/{name}.git")


@pytest.fixture(scope="session", autouse=True)
def answered_files(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The tests take and return files as a server over stdio does; this is where the answers go."""
    directory = tmp_path_factory.mktemp("answers")
    use_files(LocalFiles(directory))
    return directory


@pytest.fixture(scope="module")
def offline() -> Iterator[AgentSimulator]:
    """An agent for calls that must end before any request."""

    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError(f"this call must not reach Gitea: {request.method} {request.url}")

    with agent_session(mock_client(refuse)) as session:
        yield session


@pytest.fixture(scope="session")
def gitea_instance() -> str:
    return TEST_GITEA["GITEA_URL"]


@pytest.fixture(scope="session")
def gitea_token() -> str:
    return TEST_GITEA["GITEA_TOKEN"]


@pytest.fixture(scope="session")
def public_allowed() -> Iterator[None]:
    set_allow_public(True)
    yield
    set_allow_public(False)


@pytest.fixture(scope="session")
def agent(public_allowed: None, gitea_instance: str, gitea_token: str) -> Iterator[AgentSimulator]:
    """An agent of the admin of the test Gitea."""
    settings = Settings(gitea_url=gitea_instance, gitea_token=gitea_token)
    with agent_session(GiteaClient(settings=settings)) as session:
        yield session


@pytest.fixture
def ssh_pubkey(tmp_path: Path) -> str:
    path = tmp_path / "key"
    subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-f", str(path), "-N", "", "-q"],
        check=True,
    )
    return path.with_suffix(".pub").read_text().strip()
