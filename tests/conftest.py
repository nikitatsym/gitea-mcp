"""Integration test fixtures.

This conftest does NOT manage the Docker lifecycle. It assumes a Gitea
instance is already running with a valid token recorded in `tests/.env`
(produced by `scripts/bootstrap.py` — usually invoked via `npm run gitea:up`).

Integration tests are opt-in (deselected by default). When explicitly
selected without a running instance they fail loudly (see
pytest_collection_modifyitems), never skip silently into a false green.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx2
import pytest
from anyio.from_thread import BlockingPortal, start_blocking_portal
from mcp.types import CallToolResult
from mcp_plinth import ROOT, LocalFiles, ToolError, use_files
from mcp_plinth.testing import Session, connect
from spec import undeclared

from gitea_mcp import GiteaClient, Settings
from gitea_mcp.config import set_allow_public
from gitea_mcp.server import build, server

# All tests see the schemas of a server without --allow-public; the calls follow the flag of the moment.
build()

TESTS_DIR = Path(__file__).parent
ENV_FILE = TESTS_DIR / ".env"

# Constants kept here so individual integration tests can still reference
# the admin user without round-tripping through env.
ADMIN_USER = "testadmin"
ADMIN_PASS = "testadmin1234"


def _read_env_file() -> dict[str, str]:
    if not ENV_FILE.exists():
        return {}
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


# The tests create and delete data, and the environment may name a live server. So only the file
# says where they go, and the server's own client, which reads the environment, finds nothing.
TEST_GITEA = _read_env_file()
for _name in [name for name in os.environ if name.lower() in Settings.model_fields]:
    del os.environ[_name]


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


# ── Agent simulator ───────────────────────────────────────────────────────────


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
def agent_session(client: GiteaClient) -> Iterator[AgentSimulator]:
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


# ── Test helpers ──────────────────────────────────────────────────────────────


def file_text(agent: AgentSimulator, **where: Any) -> str:
    """The content of a file of a repository."""
    answer = agent.op("gitea_read", "RepoGetRawFileOrLFS", **where)
    return Path.from_uri(answer["file"]).read_bytes().decode()


def wait_for_pr_mergeable(
    agent: AgentSimulator,
    owner: str,
    repo: str,
    index: int,
    *,
    timeout: float = 30.0,
    interval: float = 1.0,
) -> dict:
    """Block until Gitea has computed the PR's `mergeable` flag.

    Gitea derives `mergeable` asynchronously after PR creation. Calling
    `/repos/{owner}/{repo}/pulls/{index}/merge` while it's still `null` gets
    a misleading 405 with body `{"message": "Please try again later"}` — the
    HTTP verb is fine, the merge engine just hasn't finished its test-merge
    yet.

    Polls `get_pull_request` every `interval` seconds for up to `timeout`.
    Returns the final PR snapshot once `mergeable=True`. Three failure modes
    surface as `AssertionError` (so the calling test fails loudly instead of
    silently retrying forever or masking a real merge-blocking condition):

      - mergeable=False before timeout — real obstruction (conflicts, draft,
        branch protection). The caller would otherwise have gotten the same
        405 on the next merge attempt; raising here points at the cause.
      - PR moved to state='closed' / 'merged' while we were waiting —
        someone else (or a hook) acted; merging again is a no-op or error.
      - Timeout — `mergeable` never converged. Surfaces the last snapshot
        so the failure message names what the polling saw.
    """
    deadline = time.monotonic() + timeout
    last_pr: dict | None = None
    while time.monotonic() < deadline:
        pr = agent.op("gitea_read", "RepoGetPullRequest", owner=owner, repo=repo, index=index)
        last_pr = pr
        state = pr.get("state")
        if state in ("closed", "merged") or pr.get("merged"):
            raise AssertionError(
                f"PR #{index} is no longer open while waiting for mergeable: "
                f"state={state!r}, merged={pr.get('merged')!r}. "
                "Something else moved the PR before the test could merge it."
            )
        mergeable = pr.get("mergeable")
        has_conflicts = pr.get("has_merge_conflicts")
        if mergeable is True:
            return pr
        # Gitea flips mergeable to False before has_merge_conflicts converges;
        # only trust False once conflicts is also set (True/False).
        if mergeable is False and has_conflicts is not None:
            raise AssertionError(
                f"PR #{index} reached mergeable=False before timeout: "
                f"state={state!r}, "
                f"has_merge_conflicts={has_conflicts!r}, "
                f"draft={pr.get('draft')!r}. Gitea will reject the merge."
            )
        time.sleep(interval)
    snapshot = (
        f"state={last_pr.get('state')!r}, "
        f"mergeable={last_pr.get('mergeable')!r}, "
        f"has_merge_conflicts={last_pr.get('has_merge_conflicts')!r}"
        if last_pr else "no PR snapshot captured"
    )
    raise AssertionError(
        f"PR #{index} mergeable status did not converge within {timeout}s. "
        f"Last snapshot: {snapshot}. "
        "Gitea's async mergeability checker did not finish; try increasing "
        "the timeout or check the gitea logs."
    )


def wait_for_workflow_run(
    agent: AgentSimulator,
    owner: str,
    repo: str,
    *,
    timeout: float = 20.0,
    interval: float = 0.5,
) -> dict:
    """Block until a dispatched workflow run is recorded, then return it.

    `dispatch_workflow` answers 204 before the run row exists, so reading it
    back needs a poll. With no act_runner registered the run then parks in
    `queued` forever — which is enough for the run/job read ops.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        runs = agent.op("gitea_read", "GetWorkflowRuns", owner=owner, repo=repo)["items"]
        if runs:
            return runs[0]
        time.sleep(interval)
    raise AssertionError(
        f"No workflow run appeared for {owner}/{repo} within {timeout}s after "
        "dispatch. Check that GITEA__actions__ENABLED is set and that the "
        "workflow file declares `on: workflow_dispatch`."
    )


def upload_generic_package(
    name: str,
    version: str,
    filename: str,
    content: bytes,
) -> None:
    """Publish a generic package so the package read/delete ops have a target.

    Gitea's upload endpoint lives outside /api/v1 and has no MCP tool, so this
    is provisioning done over raw HTTP — the package ops are what's under test.
    """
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


# ── Fixtures ──────────────────────────────────────────────────────────────────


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
    """URL of the running Gitea instance."""
    return TEST_GITEA["GITEA_URL"]


@pytest.fixture(scope="session")
def gitea_token() -> str:
    """API token for the test instance."""
    return TEST_GITEA["GITEA_TOKEN"]


@pytest.fixture(scope="session")
def configure_env(gitea_instance: str, gitea_token: str):
    """Enable public-repo creation for the integration tests; production keeps
    its private-by-default safeguard.
    """
    set_allow_public(True)
    yield
    set_allow_public(False)


@pytest.fixture(scope="session")
def agent(configure_env, gitea_instance: str, gitea_token: str) -> Iterator[AgentSimulator]:
    """Return an AgentSimulator connected to the test Gitea instance."""
    settings = Settings(gitea_url=gitea_instance, gitea_token=gitea_token)
    with agent_session(GiteaClient(settings=settings)) as session:
        yield session


@pytest.fixture
def ssh_pubkey() -> str:
    # Fresh temp dir per call so re-runs don't hit ssh-keygen's overwrite prompt.
    path = Path(tempfile.mkdtemp()) / "key"
    subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-f", str(path), "-N", "", "-q"],
        check=True,
    )
    return path.with_suffix(".pub").read_text().strip()
