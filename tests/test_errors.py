"""Mistakes of the caller that Python or httpx2 finds are refusals too, not crashes; what an error of Gitea adds."""

from __future__ import annotations

from typing import Any

import httpx2
import pytest
from conftest import AgentSimulator, agent_session, mock_client
from mcp_plinth import ToolError

READ, WRITE = "gitea_read", "gitea_write"
REPO = {"owner": "me", "repo": "proj"}
NOT_A_REGEX = {"filter": "error("}


@pytest.mark.parametrize(
    ("group", "operation", "params", "why"),
    [
        (READ, "DownloadActionsRunJobLogs", {"job_id": 1} | NOT_A_REGEX, "^filter: not a regular expression: missing "),
        (READ, "GetWorkflowRunLogs", {"run": 1} | NOT_A_REGEX, "^filter: not a regular expression: missing "),
        (WRITE, "IssueCreateIssueAttachment", {"index": 1, "attachment": {"file": "file:///no/such"}}, "  - attachment - .*There is no file /no/such "),
        (READ, "IssueListIssues", {"q": "a" * 70_000}, "^nothing was sent, .*: URL.* too long$"),
    ],
)
def test_wrong_params_are_refused_before_a_request(
    offline: AgentSimulator, group, operation, params, why
) -> None:
    with pytest.raises(ToolError, match=why):
        offline.text(group, operation, **REPO, **params)


PARTLY = "Gitea may have applied a part of this change before the error"


@pytest.mark.parametrize(
    ("operation", "params", "statuses", "partly"),
    [
        ("IssueEditIssue", {"title": "t"}, {"PATCH": 400}, True),
        ("IssueEditIssue", {"title": "t"}, {"PATCH": 500}, True),
        # Nothing was changed: Gitea redirects, or an answer to the lookup before the request ends the call.
        ("IssueEditIssue", {"title": "t"}, {"PATCH": 301}, False),
        ("IssueEditIssue", {"title": "t", "milestone": 4}, {"GET": 404}, False),
        ("IssueEditIssue", {"title": "t", "milestone": 4}, {"GET": 500}, False),
        ("IssueCreateComment", {"body": "b"}, {"POST": 500}, False),
    ],
)
def test_only_an_error_of_gitea_can_leave_an_issue_partly_changed(
    operation: str, params: dict[str, Any], statuses: dict[str, int], partly: bool
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(statuses[request.method], json={"message": "why"}, headers={"Location": "/new"})

    with agent_session(mock_client(handler)) as agent, pytest.raises(ToolError) as refusal:
        agent.op(WRITE, operation, **REPO, index=1, **params)

    text = str(refusal.value)
    assert (PARTLY in text, "Read the issue again with IssueGetIssue" in text) == (partly, partly)
    if partly:
        assert text.startswith(f'API {statuses["PATCH"]} PATCH /repos/me/proj/issues/1: {{"message":"why"}}\n')


NEW_PULL = {"title": "t", "head": "h", "base": "b", "body": "<brief>b</brief>"}
OPENED = "Gitea may have opened the pull request before the error"


@pytest.mark.parametrize(
    ("operation", "params", "status", "told"),
    [
        ("RepoEdit", {"name": "n"}, 400, f"{PARTLY}, such as the name"),
        ("RepoEdit", {"name": "n"}, 301, ""),
        ("RepoEditPullRequest", {"index": 1, "title": "t"}, 412, PARTLY),
        ("RepoCreatePullRequest", NEW_PULL, 500, OPENED),
        # Gitea asks for the reviews last, and they fail with 500 only.
        ("RepoCreatePullRequest", NEW_PULL, 409, ""),
    ],
)
def test_an_error_after_which_a_part_may_be_done_says_so(operation, params, status: int, told: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json={"message": "why"}, headers={"Location": "/new"})

    with agent_session(mock_client(handler)) as agent, pytest.raises(ToolError) as refusal:
        agent.op(WRITE, operation, **REPO, **params)

    assert str(refusal.value).partition("\n")[2].startswith(told)
    assert bool(told) == ("\n" in str(refusal.value))
