"""Files on their way between Gitea and the caller: where the token goes, and what is not a file.

test_files_on_gitea.py moves them through a real Gitea.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
from conftest import Crash, agent_session, mock_client
from mcp_plinth import ToolError

READ, WRITE = "gitea_read", "gitea_write"
REPO = {"owner": "me", "repo": "proj"}
CONTENT = bytes(range(256)) * 3
MIB = 2**20

DOWNLOADS = {
    "DownloadArtifact": {"artifact_id": 1},
    "IssueDownloadIssueAttachment": {"index": 1, "attachment_id": 2},
    "IssueDownloadIssueCommentAttachment": {"id": 1, "attachment_id": 2},
    "RepoDownloadReleaseAttachment": {"id": 1, "attachment_id": 2},
    "RepoGetArchive": {"archive": "main.zip"},
    "RepoGetRawFileOrLFS": {"filepath": "dir/logo.png"},
}
UPLOADS = {
    "IssueCreateIssueAttachment": {"index": 1},
    "IssueCreateIssueCommentAttachment": {"id": 1},
    "RepoCreateReleaseAttachment": {"id": 1},
}

Answer = Callable[[httpx2.Request], httpx2.Response]


def _file(content: Any = CONTENT, name: str = "filename=a.zip") -> httpx2.Response:
    return httpx2.Response(200, content=content, headers={"Content-Disposition": f"attachment; {name}"})


def _gitea(answer: Answer, requests: list[httpx2.Request]) -> Answer:
    """Gitea whose ROOT_URL is not the address that the server has; `answer` serves the files."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if "/assets/" in request.url.path:
            link = "https://root-url.example.com/attachments/a-uuid"
            return httpx2.Response(200, json={"browser_download_url": link})
        return answer(request)

    return handler


def _get(operation: str, answer: Answer, requests: list[httpx2.Request] | None = None) -> dict[str, Any]:
    client = mock_client(_gitea(answer, [] if requests is None else requests))
    with agent_session(client) as agent:
        return agent.op(READ, operation, **REPO, **DOWNLOADS[operation])


def _to_storage(answer: Answer) -> Answer:
    """Gitea that sends the caller to a storage, which gives `answer`."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "s3.example.com":
            return answer(request)
        signed = "https://s3.example.com/lfs/ab/cd?X-Amz-Signature=s1gned"
        return httpx2.Response(302, headers={"Location": signed})

    return handler


@pytest.mark.parametrize("operation", DOWNLOADS)
def test_the_token_goes_to_gitea_and_not_to_its_storage(operation: str) -> None:
    requests: list[httpx2.Request] = []

    answer = _get(operation, _to_storage(lambda request: _file()), requests)

    assert Path.from_uri(answer["file"]).read_bytes() == CONTENT
    *to_gitea, to_storage = requests
    assert {request.url.host for request in to_gitea} == {"gitea.example.com"}
    assert {request.headers["authorization"] for request in to_gitea} == {"token test-token"}
    assert to_storage.url.host == "s3.example.com"
    assert "authorization" not in to_storage.headers
    assert "test-token" not in f"{to_storage.url} {to_storage.headers.raw}"


def _sign_in(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, html="<title>Sign in</title>")


def _breaks_off(request: httpx2.Request) -> httpx2.Response:
    def half() -> Iterator[bytes]:
        yield CONTENT
        raise httpx2.RemoteProtocolError("peer closed connection", request=request)

    return _file(half())


@pytest.mark.parametrize("operation", DOWNLOADS)
@pytest.mark.parametrize(
    ("answer", "kind", "why"),
    [
        (lambda r: httpx2.Response(404, json={"message": "gone"}), ToolError, r'^API 404 GET .*{"message":"gone"}'),
        (_to_storage(lambda r: httpx2.Response(403, text="AccessDenied")), ToolError, "^API 403 GET https://s3.example.com/lfs/ab/cd: AccessDenied$"),
        (_to_storage(_sign_in), Crash, "s3.example.com has answered with text/html.*, not with a file"),
        (_sign_in, Crash, "gitea.example.com has answered with text/html.*, not with a file"),
        (_breaks_off, ToolError, "failed: RemoteProtocolError: peer closed connection"),
    ],
    ids=["gitea-refuses", "storage-refuses", "page-after-a-redirect", "page", "breaks-off"],
)
def test_what_is_not_the_whole_file_is_an_error_and_leaves_none(
    answered_files: Path, operation: str, answer: Answer, kind: type[Exception], why: str
) -> None:
    before = set(answered_files.iterdir())

    with agent_session(mock_client(_gitea(answer, []))) as agent, pytest.raises(kind, match=why) as failure:
        agent.op(READ, operation, **REPO, **DOWNLOADS[operation])

    assert "s1gned" not in str(failure.value)
    assert set(answered_files.iterdir()) == before


@pytest.mark.parametrize(
    ("header", "name"),
    [
        ("filename=proj-main.tar.gz", "proj-main.tar.gz"),
        (r'filename="a \"b\"; c=1.txt"', 'a "b"; c=1.txt'),
        ("filename=\"r_sum_ 1.pdf\"; filename*=utf-8''r%C3%A9sum%C3%A9%201.pdf", "r\u00e9sum\u00e9 1.pdf"),
    ],
)
def test_a_file_has_the_name_that_gitea_gives_it(header: str, name: str) -> None:
    answer = _get("RepoGetArchive", lambda request: _file(name=header))

    assert (answer["name"], Path.from_uri(answer["file"]).name) == (name, name)


def _slow(request: httpx2.Request) -> httpx2.Response:
    """Gitea that is silent for two minutes, while it packs an archive or stores a large file."""
    if request.extensions["timeout"]["read"] < 120:
        raise httpx2.ReadTimeout("timed out", request=request)
    return _file(b"{}")


@pytest.mark.parametrize("operation", DOWNLOADS)
def test_gitea_has_time_to_make_a_file(operation: str) -> None:
    assert _get(operation, _slow)["bytes"] == 2


@pytest.mark.parametrize("operation", UPLOADS)
def test_gitea_has_time_to_store_a_file(operation: str, tmp_path: Path) -> None:
    (path := tmp_path / "a.zip").write_bytes(CONTENT)

    with agent_session(mock_client(_slow)) as agent:
        sent = agent.op(WRITE, operation, **REPO, **UPLOADS[operation], attachment={"file": path.as_uri()})

    assert sent == {}


@pytest.mark.parametrize(
    ("operation", "params"),
    [("OrgUpdateAvatar", {"org": "o"}), ("RepoUpdateAvatar", REPO), ("UserUpdateAvatar", {})],
)
def test_an_avatar_over_the_limit_is_refused_before_it_is_read(
    tmp_path: Path, operation: str, params: dict[str, Any]
) -> None:
    images: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        images.append(json.loads(request.content)["image"])
        return httpx2.Response(204)

    largest, larger, huge = (tmp_path / name for name in ("largest", "larger", "huge"))
    largest.write_bytes(b"\xff" * MIB)
    larger.write_bytes(b"\xff" * (MIB + 1))
    with huge.open("wb") as file:
        file.truncate(2**40)  # takes no space on the disk, but does not fit into the memory
    with agent_session(mock_client(handler)) as agent:
        for path in (larger, huge):
            why = f"image - has {path.stat().st_size} bytes, more than the limit of {MIB}"
            with pytest.raises(ToolError, match=why):
                agent.op(WRITE, operation, **params, image={"file": path.as_uri()})
        assert images == []
        agent.op(WRITE, operation, **params, image={"file": largest.as_uri()})

    assert [base64.b64decode(image) for image in images] == [largest.read_bytes()]
