"""The <brief> that a new text of an issue or a pull request must have."""

import importlib
import json

import httpx2
import pytest
from conftest import agent_session, mock_client
from mcp_plinth import ToolError

import gitea_mcp.prepare as _prepare_mod

REPO = {"owner": "me", "repo": "proj"}
NEW_PULL = REPO | {"title": "t", "head": "h", "base": "b"}


@pytest.fixture(autouse=True)
def _require_brief_on(monkeypatch):
    """Ensure brief validation is on for all tests (unless overridden)."""
    monkeypatch.setenv("MCP_GITEA_BRIEF_MAX", "200")
    importlib.reload(_prepare_mod)
    yield
    monkeypatch.delenv("MCP_GITEA_BRIEF_MAX", raising=False)
    importlib.reload(_prepare_mod)


class TestValidateBrief:
    def test_valid_brief(self):
        _prepare_mod.validate_brief("<brief>Short summary</brief>\n\nFull body.")

    def test_missing_brief_raises(self):
        with pytest.raises(ToolError, match="must contain"):
            _prepare_mod.validate_brief("Body without brief tag")

    def test_blank_brief_raises(self):
        with pytest.raises(ToolError, match="must contain"):
            _prepare_mod.validate_brief("<brief> </brief>\n\nBody.")

    def test_none_body_raises(self):
        with pytest.raises(ToolError, match="must contain"):
            _prepare_mod.validate_brief(None)

    def test_empty_body_raises(self):
        with pytest.raises(ToolError, match="must contain"):
            _prepare_mod.validate_brief("")

    def test_brief_too_long(self):
        with pytest.raises(ToolError, match="too long"):
            _prepare_mod.validate_brief(f"<brief>{'x' * 201}</brief>")

    def test_brief_at_max_length(self):
        _prepare_mod.validate_brief(f"<brief>{'x' * 200}</brief>")

    def test_brief_multiline(self):
        _prepare_mod.validate_brief("<brief>Line one\nline two</brief>\n\nBody.")


class TestValidateBriefDisabled:
    def test_no_brief_passes_when_disabled(self, monkeypatch):
        monkeypatch.setenv("MCP_GITEA_BRIEF_MAX", "0")
        importlib.reload(_prepare_mod)
        _prepare_mod.validate_brief("No brief here, no problem")

    def test_none_passes_when_disabled(self, monkeypatch):
        monkeypatch.setenv("MCP_GITEA_BRIEF_MAX", "0")
        importlib.reload(_prepare_mod)
        _prepare_mod.validate_brief(None)


class TestCustomMaxLength:
    def test_custom_max_length(self, monkeypatch):
        monkeypatch.setenv("MCP_GITEA_BRIEF_MAX", "50")
        importlib.reload(_prepare_mod)
        _prepare_mod.validate_brief(f"<brief>{'x' * 50}</brief>")
        with pytest.raises(ToolError, match="too long"):
            _prepare_mod.validate_brief(f"<brief>{'x' * 51}</brief>")


@pytest.mark.parametrize(
    ("operation", "params", "why"),
    [
        ("RepoCreatePullRequest", NEW_PULL, "must contain a <brief>"),
        ("RepoCreatePullRequest", NEW_PULL | {"body": "text"}, "must contain a <brief>"),
        ("RepoCreatePullRequest", NEW_PULL | {"body": f"<brief>{'x' * 201}</brief>"}, "<brief> too long"),
        ("RepoCreatePullRequest", NEW_PULL | {"body": "<brief>b</brief> text"}, None),
        ("RepoEditPullRequest", REPO | {"index": 1, "body": "text"}, "must contain a <brief>"),
        ("RepoEditPullRequest", REPO | {"index": 1, "body": ""}, "must contain a <brief>"),
        ("RepoEditPullRequest", REPO | {"index": 1, "body": "<brief>b</brief>"}, None),
        ("RepoEditPullRequest", REPO | {"index": 1, "title": "t"}, None),
    ],
)
def test_a_pull_request_needs_a_brief_as_an_issue_does(operation, params, why):
    bodies = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content).get("body"))
        return httpx2.Response(200, json={})

    with agent_session(mock_client(handler)) as agent:
        result = agent.outcome("gitea_write", operation, **params)
        shown = agent.op("gitea_write", "schema", op=operation)["properties"]["body"]

    assert bodies == ([] if why else [params.get("body")])
    assert result.is_error == bool(why)
    assert (why or "") in result.content[0].text
    assert "with a <brief>one-line summary</brief>" in shown["description"]
