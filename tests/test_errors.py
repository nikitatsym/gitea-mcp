"""Mistakes of the caller that Python or httpx2 finds are refusals too, not crashes."""

from __future__ import annotations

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
        (READ, "GetWorkflowJobLogs", {"job_id": 1} | NOT_A_REGEX, "  - filter - .*not a regular expression: missing "),
        (READ, "GetWorkflowRunLogs", {"run_id": 1} | NOT_A_REGEX, "  - filter - .*not a regular expression: missing "),
        (WRITE, "IssueCreateIssueAttachment", {"index": 1, "attachment": {"file": "file:///no/such"}}, "  - attachment - .*There is no file /no/such "),
        (READ, "GetFilesContentsQuery", {"files": ["a" * 70_000]}, "^nothing was sent, .*: URL.* too long$"),
    ],
)
def test_wrong_params_are_refused_before_a_request(
    offline: AgentSimulator, group, operation, params, why
) -> None:
    with pytest.raises(ToolError, match=why):
        offline.text(group, operation, **REPO, **params)


def test_basic_auth_without_a_known_user_is_refused() -> None:
    client = mock_client(lambda request: httpx2.Response(200, json={}))
    with agent_session(client) as agent, pytest.raises(ToolError) as refusal:
        agent.text(READ, "ListUserAccessTokens")

    assert str(refusal.value) == (
        "username/password unresolved - pass them as args, or ensure GITEA_TOKEN is set and "
        "has read:user (or all) scope"
    )
