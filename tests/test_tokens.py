"""The access tokens of a user, for which Gitea wants a password: what goes to it, and as whom."""

from __future__ import annotations

import base64
from typing import Any

import httpx2
import pytest
from conftest import AgentSimulator, agent_session, mock_client
from mcp_plinth import ToolError

OPERATIONS = [
    ("gitea_read", "UserGetTokens", {}),
    ("gitea_admin_write", "UserCreateToken", {"name": "n", "scopes": ["all"]}),
    ("gitea_admin_write", "UserDeleteAccessToken", {"token": "7"}),
]
TOKEN = "test-token"
"""That of the server."""


class Gitea:
    """Knows the users `me`, whose token the server has, and `other`; collects who asks for what."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        kind, _, login = request.headers["authorization"].partition(" ")
        self.asked.append((request.url.path, base64.b64decode(login).decode() if kind == "Basic" else kind))
        if request.url.path == "/api/v1/user":
            return httpx2.Response(200, json={"login": "me"})
        if request.url.path.split("/")[4] not in ("me", "other"):
            return httpx2.Response(404, json={"message": "user does not exist"})
        return httpx2.Response(200, json=[], headers={"X-Total-Count": "0"})

    def call(self, group: str, operation: str, **params: Any) -> None:
        with agent_session(mock_client(self)) as agent:
            agent.text(group, operation, **params)


@pytest.mark.parametrize(("group", "operation", "params"), OPERATIONS)
@pytest.mark.parametrize(
    ("given", "login"),
    [
        ({"username": "other", "password": "secret"}, "other:secret"),
        ({"password": "secret"}, "me:secret"),
        ({"username": "other"}, f"other:{TOKEN}"),
        ({}, f"me:{TOKEN}"),
    ],
)
def test_the_password_of_the_caller_goes_first(group, operation, params, given, login) -> None:
    gitea = Gitea()

    gitea.call(group, operation, **params, **given)

    *before, (path, sent) = gitea.asked
    assert before == ([] if "username" in given else [("/api/v1/user", "token")])
    assert sent == login
    assert path.startswith(f"/api/v1/users/{given.get('username', 'me')}/tokens")


@pytest.mark.parametrize(("group", "operation", "params"), OPERATIONS)
def test_a_name_with_a_line_break_is_refused_and_does_not_crash(group, operation, params) -> None:
    refusal = pytest.raises(ToolError, match="^API 404 .* /users/a%0Ab/tokens.*user does not exist")
    with agent_session(mock_client(Gitea())) as agent, refusal:
        agent.text(group, operation, **params, username="a\nb", password="secret")


@pytest.mark.parametrize(("group", "operation", "params"), OPERATIONS)
def test_an_empty_password_does_not_turn_into_the_token_of_the_server(
    offline: AgentSimulator, group, operation, params
) -> None:
    with pytest.raises(ToolError, match="  - password - must not be empty: omit it to use the token of this server"):
        offline.text(group, operation, **params, username="other", password="")
