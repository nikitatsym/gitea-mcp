"""The common request function and the manual hooks, through an MCP session."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx2
import pytest
from conftest import AgentSimulator, agent_session, mock_client

REPO = {"owner": "me", "repo": "proj"}


class Gitea:
    """Serves numbered users in pages of at most `cap`, with or without the total."""

    def __init__(self, count: int, cap: int, total: bool = True) -> None:
        self.users = [{"id": i} for i in range(count)]
        self.cap = cap
        self.total = total
        self.queries: list[dict[str, str]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        query = dict(request.url.params)
        self.queries.append(query)
        size = min(int(query.get("limit", 30)), self.cap)
        start = (int(query.get("page", 1)) - 1) * size
        headers = {"X-Total-Count": str(len(self.users))} if self.total else {}
        return httpx2.Response(200, json=self.users[start : start + size], headers=headers)

    def ids(self, **params: Any) -> list[int]:
        with agent_session(mock_client(self)) as agent:
            return [u["id"] for u in agent.op("gitea_admin_read", "AdminSearchUsers", **params)]


@pytest.mark.parametrize("total", [True, False])
def test_a_list_without_a_page_is_whole_even_if_the_server_cuts_the_page_size(total) -> None:
    gitea = Gitea(count=7, cap=3, total=total)

    assert gitea.ids(limit=100, q="x") == list(range(7))
    assert [q["page"] for q in gitea.queries][:3] == ["1", "2", "3"]
    assert {(q["limit"], q["q"]) for q in gitea.queries} == {("100", "x")}


def test_a_list_with_a_page_is_that_page_only() -> None:
    gitea = Gitea(count=7, cap=50)

    assert gitea.ids(page=2, limit=3) == [3, 4, 5]
    assert gitea.queries == [{"page": "2", "limit": "3"}]


@pytest.mark.parametrize(
    ("operation", "items"), [("IssueListIssues", None), ("GetWorkflowRuns", "workflow_runs")]
)
def test_a_list_that_may_be_long_comes_in_pages_of_20(operation, items) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        size, page = (int(request.url.params[name]) for name in ("limit", "page"))
        found = [{"id": i} for i in range(45)][(page - 1) * size : page * size]
        headers = {"X-Total-Count": "45"}
        return httpx2.Response(200, json={items: found} if items else found, headers=headers)

    def ids(**params: Any) -> list[int]:
        found = agent.op("gitea_read", operation, **REPO, brief=False, **params)
        return [item["id"] for item in found]

    with agent_session(mock_client(handler)) as agent:
        assert ids() == list(range(20))
        assert ids(page=2) == list(range(20, 40))
        assert ids(page=4) == []
        assert ids(limit=30) == list(range(30))
        text = agent.text("gitea_read", "help", search=operation)

    assert "page?: int=1, limit?: int=20" in text
    assert "To get the rest, ask for the next pages until one is empty." in text


def _failure(agent: AgentSimulator, group: str, operation: str, **params: Any) -> str:
    result = agent.outcome(group, operation, **params)
    assert result.is_error
    return result.content[0].text


def _unreachable(request: httpx2.Request) -> httpx2.Response:
    raise AssertionError(f"a refused call reached Gitea: {request.url}")


@pytest.mark.parametrize("name", ["", ".", ".."])
def test_a_path_value_cannot_lead_to_another_endpoint(name) -> None:
    with agent_session(mock_client(_unreachable)) as agent:
        error = _failure(agent, "gitea_admin_write", "AdminDeleteUser", username=name)

    assert error == f"username: {name!r} does not name anything"


def test_a_raw_file_that_is_not_text_is_an_error() -> None:
    with agent_session(mock_client(lambda r: httpx2.Response(200, content=b"\xff\xfe"))) as agent:
        error = _failure(agent, "gitea_read", "RepoGetRawFile", **REPO, filepath="logo.png")

    assert "/repos/me/proj/raw/logo.png is not UTF-8 text" in error


def test_nested_files_are_encoded_and_omitted_fields_stay_out() -> None:
    bodies: list[Any] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        return httpx2.Response(201, json={})

    files = [
        {"operation": "create", "path": "a", "content": "\u00e9\n"},
        {"operation": "delete", "path": "b", "sha": "1"},
    ]
    with agent_session(mock_client(handler)) as agent:
        agent.op("gitea_write", "RepoChangeFiles", **REPO, files=files)
        misspelled = [{"operation": "create", "path": "a", "contents": "x"}]
        error = _failure(agent, "gitea_write", "RepoChangeFiles", **REPO, files=misspelled)

    content = base64.b64encode("\u00e9\n".encode()).decode()
    assert bodies == [{"files": [files[0] | {"content": content}, files[1]]}]
    assert "files.0.contents - Extra inputs are not permitted" in error


def test_a_repository_can_be_edited_but_not_published() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=json.loads(request.content))

    with agent_session(mock_client(handler)) as agent:
        edited = agent.op("gitea_write", "RepoEdit", **REPO, description="new")
        error = _failure(agent, "gitea_write", "RepoEdit", **REPO, private=False)

    assert edited == {"description": "new"}
    assert error.startswith("Public repos are not allowed")


@pytest.mark.parametrize(
    ("operation", "answer", "advice"),
    [
        ("RepoGetContents", [], "docs is a directory; list it with RepoGetDirContents"),
        ("RepoGetDirContents", {}, "docs is not a directory; read it with RepoGetContents"),
    ],
)
def test_a_file_and_a_directory_are_not_confused(operation, answer, advice) -> None:
    with agent_session(mock_client(lambda r: httpx2.Response(200, json=answer))) as agent:
        assert _failure(agent, "gitea_read", operation, **REPO, filepath="docs") == advice
