"""The common request function and the manual hooks, through an MCP session."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx2
import pytest
from conftest import AgentSimulator, agent_session, mock_client
from mcp_plinth import ToolError

REPO = {"owner": "me", "repo": "proj"}


def _refusal(agent: AgentSimulator, group: str, operation: str, **params: Any) -> str:
    with pytest.raises(ToolError) as refusal:
        agent.text(group, operation, **params)
    return str(refusal.value)


def test_a_redirect_is_an_error_that_names_the_new_place() -> None:
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(301, headers={"Location": "/api/v1/repos/me/renamed"})

    with agent_session(mock_client(handler)) as agent:
        error = _refusal(agent, "gitea_write", "RepoEdit", **REPO, description="new")

    assert error.startswith("API 301 PATCH /repos/me/proj: nothing was done, Gitea redirects to")
    assert "/api/v1/repos/me/renamed" in error
    assert len(requests) == 1


@pytest.mark.parametrize(
    ("operation", "params"),
    [
        ("OrgIsMember", {"org": "o", "username": "u"}),
        ("GetMediaFile", REPO | {"filepath": "logo.png"}),
        ("GetRepoArchive", REPO | {"archive": "main.zip"}),
        ("DownloadActionArtifact", REPO | {"artifact_id": 1}),
    ],
)
def test_a_redirect_that_belongs_to_the_operation_is_followed(operation, params) -> None:
    paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        paths.append(request.url.path)
        if len(paths) == 1:
            return httpx2.Response(302, headers={"Location": "/elsewhere"})
        return httpx2.Response(200, json={})

    with agent_session(mock_client(handler)) as agent:
        agent.text("gitea_read", operation, **params)

    assert paths[1:] == ["/elsewhere"]


def _unreachable(request: httpx2.Request) -> httpx2.Response:
    raise AssertionError(f"a refused call reached Gitea: {request.url}")


@pytest.mark.parametrize("name", ["", ".", ".."])
def test_a_path_value_cannot_lead_to_another_endpoint(name) -> None:
    with agent_session(mock_client(_unreachable)) as agent:
        error = _refusal(agent, "gitea_admin_write", "AdminDeleteUser", username=name)

    assert error == f"username: {name!r} does not name anything"


def test_a_raw_file_that_is_not_text_is_an_error() -> None:
    with agent_session(mock_client(lambda r: httpx2.Response(200, content=b"\xff\xfe"))) as agent:
        error = _refusal(agent, "gitea_read", "RepoGetRawFile", **REPO, filepath="logo.png")

    assert error.startswith("/repos/me/proj/raw/logo.png is not UTF-8 text: ")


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
        agent.op("gitea_delete", "RepoChangeAndDeleteFiles", **REPO, files=files)
        misspelled = [{"operation": "create", "path": "a", "contents": "x"}]
        error = _refusal(agent, "gitea_write", "RepoChangeFiles", **REPO, files=misspelled)

    content = base64.b64encode("\u00e9\n".encode()).decode()
    assert bodies == [{"files": [files[0] | {"content": content}, files[1]]}]
    assert "files.0.contents - Extra inputs are not permitted" in error


@pytest.mark.parametrize(
    ("operation", "answer", "advice"),
    [
        ("RepoGetContents", [], "docs is a directory; list it with RepoGetDirContents"),
        ("RepoGetDirContents", {}, "docs is not a directory; read it with RepoGetContents"),
    ],
)
def test_a_file_and_a_directory_are_not_confused(operation, answer, advice) -> None:
    with agent_session(mock_client(lambda r: httpx2.Response(200, json=answer))) as agent:
        assert _refusal(agent, "gitea_read", operation, **REPO, filepath="docs") == advice
