"""`agent_session` checks the requests of every test by `undeclared`: here, that it finds what is wrong."""

from __future__ import annotations

import httpx2
import pytest
from conftest import agent_session, mock_client
from spec import undeclared

BASE = "https://gitea.example.com/api/v1"
FILE = {"operation": "delete", "path": "a", "sha": "1"}


@pytest.mark.parametrize(
    ("method", "path", "body", "problem"),
    [
        ("GET", "/repos/o/r/actions/runs?head_sha=1&page=2", None, None),
        ("GET", "/repos/o/r/actions/runs?sha=1", None, "no query input sha"),
        ("GET", "/repos/o/r/actions/run", None, "no such endpoint"),
        ("PUT", "/repos/o/r/actions/runs", None, "no such endpoint"),
        ("GET", "/repos/o/r/file-contents", None, "needs body"),
        ("GET", "/version", {"a": 1}, "takes no body"),
        ("POST", "/repos/o/r/issues", {"title": "t", "milestone_id": 1}, "no field milestone_id"),
        ("POST", "/repos/o/r/issues", {"body": "t"}, "needs title"),
        ("DELETE", "/repos/o/r/issues/1/blocks", {"index": 2}, "needs owner"),
        ("POST", "/repos/o/r/contents", {"files": [FILE]}, None),
        ("POST", "/repos/o/r/contents", {"files": [FILE, FILE | {"mode": "x"}]}, "files: no field mode"),
        ("POST", "/repos/o/r/contents", {"files": [{"path": "a"}]}, "files: needs operation"),
        # A fixed segment goes before an input.
        ("GET", "/repos/issues/search?milestones=1", None, None),
        ("GET", "/repos/o/r/pulls/1.diff?binary=true", None, None),
        ("GET", "/repos/o/r/git/refs", None, None),
    ],
)
def test_a_request_that_the_spec_does_not_know_is_named(method, path, body, problem) -> None:
    found = undeclared(httpx2.Request(method, BASE + path, json=body))

    assert (found == []) if problem is None else (problem in "".join(found)), found


def test_a_session_fails_after_such_a_request() -> None:
    client = mock_client(lambda request: httpx2.Response(200, json={}))

    with pytest.raises(AssertionError, match="GET /api/v1/reops: no such endpoint"), agent_session(client):
        client.get("/reops")
