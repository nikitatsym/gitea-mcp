"""The <brief> that a new text of an issue or a pull request must have, and what the schema says of it."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from conftest import AgentSimulator
from mcp_plinth import ROOT, Operation, ToolError
from mcp_plinth.operation import bind, shown_schema

from gitea_mcp.core import groups
from gitea_mcp.operations import load

REPO = {"owner": "me", "repo": "proj"}
OTHERS = {
    "IssueCreateIssue": REPO | {"title": "t"},
    "RepoCreatePullRequest": REPO | {"title": "t", "head": "h", "base": "b"},
    "IssueEditIssue": REPO | {"index": 1},
    "RepoEditPullRequest": REPO | {"index": 1},
}
NEW = {"IssueCreateIssue", "RepoCreatePullRequest"}


@pytest.fixture(scope="module")
def built() -> dict[int, dict[str, Operation]]:
    """The operations as a server with each limit has them."""
    found = {}
    with pytest.MonkeyPatch.context() as patch:
        for limit in (0, 5):
            patch.setenv("MCP_GITEA_BRIEF_MAX", str(limit))
            found[limit] = {o.name: o for o in load(groups | {ROOT.name: ROOT}) if o.name in OTHERS}
    return found


@pytest.mark.parametrize("operation", OTHERS)
@pytest.mark.parametrize(
    ("body", "why"),
    [
        ("<brief>12345</brief>\n\ntext", None),
        ("text <brief>\n1\n2\n</brief>", None),
        ("<brief>123456</brief>", "the <brief> has 6 characters, at most 5 are taken"),
        ("text", "must contain a <brief>summary</brief> of at most 5 characters"),
        ("<brief> </brief> text", "must contain a <brief>"),
        ("", "must contain a <brief>"),
    ],
)
def test_a_text_needs_a_brief_within_the_limit(built, operation: str, body: str, why: str | None) -> None:
    params = OTHERS[operation] | {"body": body}
    assert bind(operation, built[0][operation].params, params, "")["body"] == body
    if why is None:
        assert bind(operation, built[5][operation].params, params, "")["body"] == body
        return
    with pytest.raises(ToolError) as refusal:
        bind(operation, built[5][operation].params, params, "")
    assert f"  - body - {why}" in str(refusal.value)


@pytest.mark.parametrize("operation", OTHERS)
def test_the_schema_tells_whether_a_text_is_needed_and_how_long_its_brief_may_be(built, operation: str) -> None:
    limited, free = (shown_schema(built[limit][operation].params) for limit in (5, 0))

    assert "body" not in free["required"]
    assert free["properties"]["body"]["description"].endswith("in it, if there is one.")
    assert ("body" in limited["required"]) == (operation in NEW)
    assert "Include a <brief>summary</brief> of at most 5 characters" in limited["properties"]["body"]["description"]
    assert "body" not in bind(operation, built[0][operation].params, OTHERS[operation], "")
    if operation in NEW:
        with pytest.raises(ToolError, match="  - body - Field required"):
            bind(operation, built[5][operation].params, OTHERS[operation], "")
    else:
        assert "body" not in bind(operation, built[5][operation].params, OTHERS[operation], "")


def test_help_marks_the_needed_text(offline: AgentSimulator) -> None:
    for operation in OTHERS:
        text = offline.text("gitea_write", "help", search=operation)
        assert (f"{'body' if operation in NEW else 'body?'}: str" in text, "at most 100 characters" in text) == (True, True)


@pytest.mark.parametrize("limit", ["-1", "many"])
def test_a_wrong_limit_stops_the_server(limit: str) -> None:
    started = subprocess.run(
        [sys.executable, "-m", "gitea_mcp"],
        env=os.environ | {"MCP_GITEA_BRIEF_MAX": limit}, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
    )

    assert started.returncode != 0
    assert "mcp_gitea_brief_max" in started.stderr
