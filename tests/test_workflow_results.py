"""Short views: what they leave out, and that what is left leads to the next call."""

from __future__ import annotations

from typing import Any

import httpx2
import pytest
from conftest import agent_session, mock_client
from mcp_plinth import ToolError
from spec import TABLE

RUN_PATH = "/api/v1/repos/me/proj/actions/runs/42"
COMPACT = {
    "id": 42,
    "display_title": "test run",
    "status": "completed",
    "conclusion": "cancelled",
    "event": "push",
    "head_branch": "main",
    "head_sha": "deadbeef" * 5,
    "run_number": 1,
    "path": ".gitea/workflows/ci.yml",
    "started_at": "2026-06-13T10:00:00Z",
    "completed_at": None,
}
FULL = COMPACT | {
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
        result = agent.op("gitea_execute", operation, owner="me", repo="proj", run=42)

    assert requests == [("POST", f"{RUN_PATH}/{suffix}")]
    assert result == COMPACT


def _answer(operation: str, answer: Any, **params: Any) -> Any:
    response = httpx2.Response(200, json=answer, headers={"X-Total-Count": "1"})
    with agent_session(mock_client(lambda request: response)) as agent:
        return agent.op(TABLE[operation]["group"], operation, **params)


COMMIT = {
    "sha": "0123456789" * 4,
    "commit": {
        "message": "Subject\n\nBody",
        "author": {"name": "A", "date": "2026-06-13T10:00:00Z"},
        "verification": {"verified": False, "reason": "gpg.error.not_signed_commit"},
    },
    "files": [{"filename": "a.txt", "status": "added"}],
    "stats": {"total": 1, "additions": 1, "deletions": 0},
}
SHORT = {"sha": "0123456789" * 4, "message": "Subject", "author": "A", "date": "2026-06-13T10:00:00Z"}
DETAILS = {
    "stat": {"stats": COMMIT["stats"]},
    "files": {"files": COMMIT["files"]},
    "verification": {"verification": COMMIT["commit"]["verification"]},
}


@pytest.mark.parametrize(
    "asked", [{}, {"stat": True}, {"files": True, "verification": True}, {"files": False, "verification": True}]
)
def test_a_short_commit_has_its_whole_sha_and_what_was_asked_for(asked):
    details = [DETAILS[name] for name, wanted in asked.items() if wanted]

    (commit,) = _answer("RepoGetAllCommits", [COMMIT], owner="me", repo="proj", **asked)["items"]

    assert commit == SHORT | {key: value for detail in details for key, value in detail.items()}


JOB = {
    "id": 7, "name": "check", "status": "queued", "conclusion": None, "run_id": 42, "steps": [],
    "started_at": None, "completed_at": None,
}
RUN_URL = {"run_url": "https://gitea.example.com/api/v1/repos/me/proj/actions/runs/42"}
ISSUE = {"number": 3, "title": "t", "state": "open", "brief": "b", "labels": [], "assignees": [], "updated_at": "u"}
FULL_ISSUE = ISSUE | {
    "id": 11, "body": "<brief>b</brief>", "milestone": None, "repository": {"id": 9, "full_name": "me/proj"},
}
REPO_OF = {"owner": "me", "repo": "proj"}
COLUMN = {"id": 1, "column_id": 2}


@pytest.mark.parametrize(
    ("operation", "params", "answer", "short"),
    [
        ("GetWorkflowRuns", REPO_OF, {"workflow_runs": [FULL]}, COMPACT),
        ("GetOrgWorkflowRuns", {"org": "o"}, {"workflow_runs": [FULL]}, {"repo": "me/proj"} | COMPACT),
        ("GetUserWorkflowRuns", {}, {"workflow_runs": [FULL]}, {"repo": "me/proj"} | COMPACT),
        ("ListAdminWorkflowRuns", {}, {"workflow_runs": [FULL]}, {"repo": "me/proj"} | COMPACT),
        ("ListWorkflowRunJobs", REPO_OF | {"run": 42}, {"jobs": [JOB | RUN_URL]}, JOB),
        ("GetOrgWorkflowJobs", {"org": "o"}, {"jobs": [JOB | RUN_URL]}, RUN_URL | JOB),
        ("GetUserWorkflowJobs", {}, {"jobs": [JOB | RUN_URL]}, RUN_URL | JOB),
        ("ListAdminWorkflowJobs", {}, {"jobs": [JOB | RUN_URL]}, RUN_URL | JOB),
        ("RepoListPinnedIssues", REPO_OF, [FULL_ISSUE], ISSUE),
        ("IssueSearchIssues", {}, [FULL_ISSUE], {"repo": "me/proj"} | ISSUE),
        ("IssueListBlocks", REPO_OF | {"index": 1}, [FULL_ISSUE], {"repo": "me/proj"} | ISSUE),
        ("IssueListIssueDependencies", REPO_OF | {"index": 1}, [FULL_ISSUE], {"repo": "me/proj"} | ISSUE),
        ("OrgListProjectColumnIssues", {"org": "o"} | COLUMN, [FULL_ISSUE], {"repo": "me/proj", "id": 11} | ISSUE),
        ("RepoListProjectColumnIssues", REPO_OF | COLUMN, [FULL_ISSUE], {"repo": "me/proj", "id": 11} | ISSUE),
        ("UserCurrentListProjectColumnIssues", COLUMN, [FULL_ISSUE], {"repo": "me/proj", "id": 11} | ISSUE),
    ],
)
def test_a_short_row_can_be_found_again(operation, params, answer, short):
    """In a list of several repositories a number or an id says nothing without the repository."""
    found = _answer(operation, answer, **params)

    assert (found["items"] if isinstance(found, dict) else found) == [short]


def test_an_api_error_names_the_request_and_giteas_message():
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(409, json={"message": "workflow run is still running"})

    expected = "^API 409 POST /repos/me/proj/actions/runs/42/rerun: .*workflow run is still running"
    with agent_session(mock_client(handler)) as agent, pytest.raises(ToolError, match=expected):
        agent.op("gitea_execute", "RerunWorkflowRun", owner="me", repo="proj", run=42)
