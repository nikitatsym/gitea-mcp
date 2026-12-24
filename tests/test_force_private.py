"""Without --allow-public the server makes nothing public, and tells so before the call."""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import anyio
import httpx2
import pytest
from conftest import AgentSimulator, agent_session, mock_client
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
from mcp.server.mcpserver.exceptions import ToolError
from mcp_plinth.testing import Session

from gitea_mcp import config

REPO = {"owner": "me", "repo": "proj"}
WRITE, ADMIN = "gitea_write", "gitea_admin_write"
NEW_REPOS = [
    (ADMIN, "AdminCreateRepo", {"username": "me", "name": "r"}),
    (WRITE, "CreateCurrentUserRepo", {"name": "r"}),
    (WRITE, "CreateOrgRepo", {"org": "o", "name": "r"}),
    (WRITE, "CreateOrgRepoDeprecated", {"org": "o", "name": "r"}),
    (WRITE, "GenerateRepo", {"template_owner": "me", "template_repo": "t", "owner": "me", "name": "r"}),
    ("gitea_execute", "RepoMigrate", {"clone_addr": "https://x.test/r.git", "repo_name": "r"}),
]
NEW_ORGS = [(ADMIN, "AdminCreateOrg", {"username": "me", "body_username": "o"}), (WRITE, "OrgCreate", {"username": "o"})]
OPEN = [(*new, {"private": False}) for new in NEW_REPOS]
OPEN += [(*new, {"visibility": value}) for new in NEW_ORGS for value in ("public", "limited")]
OPEN += [(*new, {}) for new in (*NEW_REPOS, *NEW_ORGS)]
OPEN += [(WRITE, "RepoEdit", REPO, {"private": False})]
OPEN += [(WRITE, "OrgEdit", {"org": "o"}, {"visibility": value}) for value in ("public", "limited")]
CLOSED = [(*new, {"private": True}) for new in NEW_REPOS]
CLOSED += [(*new, {"visibility": "private"}) for new in NEW_ORGS]
CLOSED += [(WRITE, "RepoEdit", REPO, choice) for choice in ({"private": True}, {"description": "d"})]
CLOSED += [(WRITE, "OrgEdit", {"org": "o"}, choice) for choice in ({"visibility": "private"}, {"location": "l"})]


def _sent(group: str, operation: str, params: dict[str, Any]) -> dict[str, Any]:
    bodies = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        return httpx2.Response(200, json={})

    with agent_session(mock_client(handler)) as agent:
        agent.op(group, operation, **params)
    (body,) = bodies
    return body


@pytest.mark.parametrize(("group", "operation", "params", "choice"), OPEN)
def test_what_would_be_public_is_refused(offline: AgentSimulator, group, operation, params, choice) -> None:
    must = 'visibility must be "private"' if "Org" in operation and "Repo" not in operation else "private must be true"

    with pytest.raises(ToolError) as refusal:
        offline.op(group, operation, **params, **choice)

    assert f"params - {must}, this server runs without --allow-public" in str(refusal.value)


@pytest.mark.parametrize(("group", "operation", "params", "choice"), CLOSED)
def test_what_stays_private_is_sent(group, operation, params, choice) -> None:
    assert choice.items() <= _sent(group, operation, params | choice).items()


@pytest.mark.parametrize(("group", "operation", "params", "choice"), OPEN)
def test_with_the_flag_the_caller_decides(monkeypatch, group, operation, params, choice) -> None:
    monkeypatch.setattr(config, "_allow_public", True)

    body = _sent(group, operation, params | choice)

    assert {name: body[name] for name in ("private", "visibility") if name in body} == choice


@pytest.mark.parametrize(
    ("private", "internal", "allowed", "forks"),
    [
        (False, False, False, False),
        (True, False, False, True),
        # A public repository of a private organization: its fork is private.
        (False, True, False, True),
        (False, False, True, True),
    ],
)
def test_a_fork_is_not_public_either(monkeypatch, private, internal, allowed, forks) -> None:
    monkeypatch.setattr(config, "_allow_public", allowed)
    posted = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path.startswith("/api/v1/repos/me/proj")
        if request.method == "GET":
            return httpx2.Response(200, json={"private": private, "internal": internal})
        posted.append(request.url.path)
        return httpx2.Response(202, json={})

    with agent_session(mock_client(handler)) as agent:
        result = agent.outcome(WRITE, "CreateFork", **REPO)

    assert posted == (["/api/v1/repos/me/proj/forks"] if forks else [])
    assert result.is_error != forks
    assert forks or "me/proj is public, its fork would be too" in result.content[0].text


# -- The flag of the command line --


class _Gitea(BaseHTTPRequestHandler):
    def _answer(self, data: Any) -> None:
        text = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        self.wfile.write(text)

    def do_GET(self) -> None:
        self._answer({"version": "0"})

    def do_POST(self) -> None:
        self._answer(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def gitea_url() -> Iterator[str]:
    with ThreadingHTTPServer(("127.0.0.1", 0), _Gitea) as server:
        threading.Thread(target=server.serve_forever).start()
        yield f"http://127.0.0.1:{server.server_port}"
        server.shutdown()


@pytest.mark.parametrize("flags", [[], ["--allow-public"]])
def test_help_and_schema_follow_the_flag(gitea_url: str, flags: list[str]) -> None:
    async def talk() -> tuple[str, dict[str, Any], str]:
        environment = {**os.environ, "GITEA_URL": gitea_url, "GITEA_TOKEN": "t"}
        command = StdioServerParameters(command=sys.executable, args=["-m", "gitea_mcp", *flags], env=environment)
        async with Client(command) as client:
            session = Session(client)
            text = await session.call(WRITE, "help", {"search": "CreateCurrentUserRepo"})
            schema = json.loads(await session.call(WRITE, "schema", {"op": "CreateCurrentUserRepo"}))
            called = await client.call_tool(
                WRITE, {"operation": "CreateCurrentUserRepo", "params": {"name": "r", "private": False}}
            )
            return text, schema, called.content[0].text

    text, schema, answer = anyio.run(talk)

    signature = next(line for line in text.splitlines() if "CreateCurrentUserRepo(" in line)
    told = schema["properties"]["private"]["description"]
    if flags:
        assert "private?: bool" in signature
        assert schema["required"] == ["name"]
        assert "--allow-public" not in text + told
        assert json.loads(answer) == {"name": "r", "private": False}
    else:
        assert "private: True" in signature
        assert schema["required"] == ["name", "private"]
        assert "Must be true: this server runs without --allow-public." in text
        assert told.endswith("Must be true: this server runs without --allow-public.")
        assert "private must be true" in answer
