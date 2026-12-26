"""The <brief> that a new text of an issue or a pull request must have, and what lists show of it."""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from typing import Any

import httpx2
import pytest
from conftest import AgentSimulator, agent_session, mock_client
from mcp_plinth import Server, ToolError
from spec import TABLE, lists_of
from test_lists import Gitea

REPO = {"owner": "me", "repo": "proj"}
OTHERS = {
    "IssueCreateIssue": REPO | {"title": "t"},
    "RepoCreatePullRequest": REPO | {"title": "t", "head": "h", "base": "b"},
    "IssueEditIssue": REPO | {"index": 1},
    "RepoEditPullRequest": REPO | {"index": 1},
}
NEW = {"IssueCreateIssue", "RepoCreatePullRequest"}
LISTS = [operation for operation in TABLE if lists_of(operation) & {"Issue", "PullRequest"}]


@pytest.fixture(scope="module")
def servers() -> dict[str, Server[Any]]:
    """A server for each limit, imported anew because the schemas tell the limit."""
    built = {}
    for limit in ("0", "5"):
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("MCP_BRIEF_MAX", limit)
            for name in [name for name in sys.modules if name.partition(".")[0] == "gitea_mcp"]:
                patch.delitem(sys.modules, name)
            module = importlib.import_module("gitea_mcp.server")
            module.build()
            built[limit] = module.server
    return built


@pytest.mark.parametrize("operation", OTHERS)
@pytest.mark.parametrize(
    ("body", "why"),
    [
        ("<brief>12345</brief>\n\ntext", None),
        ("<brief>123456</brief>", "the <brief> has 6 characters, at most 5 are allowed"),
        ("text", "must contain a <brief>summary</brief> of at most 5 characters"),
        ("<brief> </brief> text", "must contain a <brief>summary</brief> of at most 5 characters"),
        ("", "must contain a <brief>summary</brief> of at most 5 characters"),
    ],
)
def test_a_text_needs_a_brief_within_the_limit(servers, operation: str, body: str, why: str | None) -> None:
    params = OTHERS[operation] | {"body": body}
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(418)

    with agent_session(mock_client(handler), servers["5"]) as agent, pytest.raises(ToolError) as refusal:
        agent.text("gitea_write", operation, **params)
    assert (f"  - body - {why}" if why else "API 418 ") in str(refusal.value)
    assert bool(requests) == (why is None)

    with agent_session(mock_client(handler), servers["0"]) as agent, pytest.raises(ToolError, match="^API 418 "):
        agent.text("gitea_write", operation, **params)


def test_the_spec_names_the_lists_of_issues_and_of_pull_requests() -> None:
    """The next test takes its operations from there, and would have none if they were not found."""
    assert {"IssueListIssues", "OrgListProjectColumnIssues", "RepoListPullRequests"} <= set(LISTS)


@pytest.mark.parametrize(("limit", "longest"), [("5", 5), ("0", 100)])
@pytest.mark.parametrize("operation", LISTS)
def test_every_list_shows_the_brief_or_null(servers, monkeypatch, operation: str, limit: str, longest: int) -> None:
    monkeypatch.setenv("MCP_BRIEF_MAX", limit)
    bodies = ["<brief>\nb\n</brief>\n\ntext", "text", "<brief> </brief>", "", None, f"<brief>{'x' * 101}</brief>"]
    gitea = Gitea(operation, 0)
    gitea.rows = [{"id": number, "title": "t", "body": body} for number, body in enumerate(bodies)]
    where = {name: value for name, value in gitea.where.items() if name != "brief"}

    with agent_session(mock_client(gitea), servers[limit]) as agent:
        short, full = (agent.op("gitea_read", operation, **where, **asked) for asked in ({}, {"brief": False}))

    short, full = (answer["items"] if isinstance(answer, dict) else answer for answer in (short, full))
    assert [row["brief"] for row in short] == ["b", None, None, None, None, f"{'x' * longest}..."]
    assert not any("body" in row for row in short)
    assert full == gitea.rows


@pytest.mark.parametrize("operation", OTHERS)
def test_the_schema_tells_whether_a_text_is_needed_and_how_long_its_brief_may_be(servers, operation: str) -> None:
    schemas = {}
    for limit, server in servers.items():
        with agent_session(mock_client(lambda _: httpx2.Response(418)), server) as agent:
            schemas[limit] = agent.schema("gitea_write", operation)
            missing = "  - body - Field required" if limit == "5" and operation in NEW else "^API 418 "
            with pytest.raises(ToolError, match=missing):
                agent.text("gitea_write", operation, **OTHERS[operation])

    assert "body" not in schemas["0"]["required"]
    assert schemas["0"]["properties"]["body"]["description"].endswith("in it, if there is one.")
    assert ("body" in schemas["5"]["required"]) == (operation in NEW)
    assert "Include a <brief>summary</brief> of at most 5 characters" in schemas["5"]["properties"]["body"]["description"]


def test_help_marks_the_needed_text(offline: AgentSimulator) -> None:
    for operation in OTHERS:
        text = offline.text("gitea_write", "help", search=operation)
        assert (f"{'body' if operation in NEW else 'body?'}: str" in text, "at most 100 characters" in text) == (True, True)


@pytest.mark.parametrize("limit", ["-1", "many"])
def test_a_wrong_limit_stops_the_server(limit: str) -> None:
    started = subprocess.run(
        [sys.executable, "-m", "gitea_mcp"],
        env=os.environ | {"MCP_BRIEF_MAX": limit}, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
    )

    assert started.returncode != 0
    assert "MCP_BRIEF_MAX must be a whole number" in started.stderr
