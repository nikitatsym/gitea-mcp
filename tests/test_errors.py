"""Mistakes of the caller that Python or httpx2 finds are refusals too, not crashes."""

from __future__ import annotations

import pytest
from conftest import AgentSimulator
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
        (READ, "RepoGetFileContents", {"files": ["a" * 70_000]}, "^nothing was sent, .*: URL.* too long$"),
    ],
)
def test_wrong_params_are_refused_before_a_request(
    offline: AgentSimulator, group, operation, params, why
) -> None:
    with pytest.raises(ToolError, match=why):
        offline.text(group, operation, **REPO, **params)
