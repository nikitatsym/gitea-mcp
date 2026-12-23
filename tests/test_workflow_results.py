"""Workflow run results: actions return the compact run shape read ops use."""

from __future__ import annotations

import httpx2
import pytest
from conftest import agent_session, mock_client
from mcp.server.mcpserver.exceptions import ToolError

RUN_PATH = "/api/v1/repos/me/proj/actions/runs/42"
COMPACT = {
    "id": 42,
    "display_title": "test run",
    "status": "completed",
    "conclusion": "cancelled",
    "event": "push",
    "head_branch": "main",
    "head_sha": "deadbeefdead",
    "run_number": 1,
    "path": ".gitea/workflows/ci.yml",
    "started_at": "2026-06-13T10:00:00Z",
    "completed_at": None,
}
FULL = COMPACT | {
    "head_sha": "deadbeef" * 5,
    "run_attempt": 2,
    "repository_id": 9,
    "repository": {"id": 9, "full_name": "me/proj", "owner": {"id": 3, "login": "me"}},
    "actor": {"id": 3, "login": "me", "full_name": "Test User"},
    "html_url": "https://gitea.example.com/me/proj/actions/runs/1",
    "pull_requests": [],
}


@pytest.mark.parametrize(
    ("operation", "suffix"),
    [
        ("RerunWorkflowRun", "rerun"),
        ("CancelWorkflowRun", "cancel"),
        ("ForceCancelWorkflowRun", "force-cancel"),
        ("ApproveWorkflowRun", "approve"),
    ],
)
def test_run_state_actions_return_slim_run(operation, suffix):
    requests = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append((request.method, request.url.path))
        return httpx2.Response(200, json=FULL)

    with agent_session(mock_client(handler)) as agent:
        result = agent.op("gitea_execute", operation, owner="me", repo="proj", run_id=42)

    assert requests == [("POST", f"{RUN_PATH}/{suffix}")]
    assert result == COMPACT


def test_an_api_error_names_the_request_and_giteas_message():
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(409, json={"message": "workflow run is still running"})

    expected = "^API 409 POST /repos/me/proj/actions/runs/42/rerun: .*workflow run is still running"
    with agent_session(mock_client(handler)) as agent, pytest.raises(ToolError, match=expected):
        agent.op("gitea_execute", "RerunWorkflowRun", owner="me", repo="proj", run_id=42)
