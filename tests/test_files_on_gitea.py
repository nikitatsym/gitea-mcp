"""Files go to a real Gitea and come back the same, on the disk of the caller and by links.

What has been sent is read from Gitea apart from the server, and what the server gets was put there
apart from it.
"""

from __future__ import annotations

import base64
import json
import os
import random
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import tracemalloc
import zipfile
import zlib
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from hashlib import file_digest, sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Self

import httpx2
import pytest
from anyio.from_thread import start_blocking_portal
from conftest import (
    ADMIN_USER,
    TEST_GITEA,
    TESTS_DIR,
    AgentSimulator,
    agent_session,
    file_text,
    in_container,
    sql,
)
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
from mcp_plinth import ToolError
from mcp_plinth.testing import Session

from gitea_mcp import GiteaClient, Settings

pytestmark = pytest.mark.integration

READ, WRITE, DELETE = "gitea_read", "gitea_write", "gitea_delete"
REPO = {"owner": ADMIN_USER, "repo": f"files-{time.time_ns()}"}
ORG = f"files-org-{time.time_ns()}"
PATH = f"/api/v1/repos/{ADMIN_USER}/{REPO['repo']}"
NAME = 'r\u00e9sum\u00e9 "1" 50%.zip'
CONTENT = random.Random(1).randbytes(300_000) + bytes(range(256)) + b"\r\n--\r\n"
MIB = 2**20


def _gitea(method: str, path: str, **request: Any) -> httpx2.Response:
    """A request apart from the server under test; `path` may be a whole address."""
    url = path if path.startswith("http") else f"{TEST_GITEA['GITEA_URL']}{path}"
    token = {"Authorization": f"token {TEST_GITEA['GITEA_TOKEN']}"}
    headers = token | request.pop("headers", {})
    return httpx2.request(method, url, headers=headers, timeout=60, **request).raise_for_status()


def _digest(path: Path) -> str:
    with path.open("rb") as file:
        return file_digest(file, "sha256").hexdigest()


# -- The two ways of the files between the caller and the server --


class OnDisk:
    """The server runs over stdio on the machine of the caller."""

    def __init__(self, agent: AgentSimulator) -> None:
        self.agent = agent

    def send(self, path: Path) -> dict[str, str]:
        return {"file": path.as_uri()}

    def receive(self, answer: dict[str, Any], path: Path) -> None:
        assert answer.keys() == {"file", "name", "bytes", "sha256"}
        returned = Path.from_uri(answer["file"])
        shutil.move(returned, path)
        returned.parent.rmdir()


class ByLinks:
    """The server is behind a gateway, in a host that also serves the files."""

    def __init__(self, agent: AgentSimulator) -> None:
        self.agent = agent

    def send(self, path: Path) -> dict[str, str]:
        link = self.agent.op(WRITE, "upload", name=path.name)
        with path.open("rb") as file:
            login = ("file", link["token"])
            httpx2.put(link["file"], auth=login, content=file, timeout=60).raise_for_status()
        return {name: link[name] for name in ("file", "token")}

    def receive(self, answer: dict[str, Any], path: Path) -> None:
        assert answer.keys() == {"file", "token", "name", "bytes", "sha256", "expires_at", "hint"}
        got = httpx2.get(answer["file"], auth=("file", answer["token"]), timeout=60)
        path.write_bytes(got.raise_for_status().content)


Caller = OnDisk | ByLinks


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@contextmanager
def _host(directory: Path, port: int) -> Iterator[None]:
    command = [sys.executable, str(TESTS_DIR / "file_host.py"), str(directory), str(port)]
    process = subprocess.Popen(command, env=os.environ | TEST_GITEA)
    try:
        deadline = time.monotonic() + 30
        with socket.socket() as probe:
            while probe.connect_ex(("127.0.0.1", port)):
                assert process.poll() is None, "the host has exited"
                assert time.monotonic() < deadline, "the host does not listen"
                time.sleep(0.05)
        yield
    finally:
        process.terminate()
        process.wait()


@pytest.fixture(scope="module", params=["on-disk", "by-links"])
def caller(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Caller]:
    with ExitStack() as stack:
        portal = stack.enter_context(start_blocking_portal())
        if request.param == "on-disk":
            process = StdioServerParameters(command=sys.executable, args=["-m", "gitea_mcp"], env=TEST_GITEA)
            client = stack.enter_context(portal.wrap_async_context_manager(Client(process)))
            yield OnDisk(AgentSimulator(portal, Session(client)))
            return
        port = _free_port()
        stack.enter_context(_host(tmp_path_factory.mktemp("links"), port))
        client = stack.enter_context(
            portal.wrap_async_context_manager(Client(f"http://127.0.0.1:{port}/mcp"))
        )
        yield ByLinks(AgentSimulator(portal, Session(client)))


# -- What is there to attach files to, and to get them from --


@pytest.fixture(scope="module", autouse=True)
def repo(agent: AgentSimulator) -> Iterator[None]:
    agent.op(
        WRITE, "CreateCurrentUserRepo", name=REPO["repo"], private=True, auto_init=True, default_branch="main"
    )
    agent.op(WRITE, "OrgCreate", username=ORG, visibility="private")
    yield
    agent.op(DELETE, "OrgDelete", org=ORG)
    agent.op(DELETE, "RepoDelete", **REPO)


@pytest.fixture(scope="module")
def targets(agent: AgentSimulator, repo: None) -> dict[str, dict[str, int]]:
    """An issue, its comment and a release, by the operations that attach a file to them."""
    issue = agent.op(WRITE, "IssueCreateIssue", **REPO, title="t", body="<brief>b</brief>")
    comment = agent.op(WRITE, "IssueCreateComment", **REPO, index=issue["number"], body="c")
    release = agent.op(WRITE, "RepoCreateRelease", **REPO, tag_name="v1")
    return {
        "IssueCreateIssueAttachment": {"index": issue["number"]},
        "IssueCreateIssueCommentAttachment": {"id": comment["id"]},
        "RepoCreateReleaseAttachment": {"id": release["id"]},
    }


def _same(caller: Caller, answer: dict[str, Any], path: Path, content: bytes, name: str) -> None:
    """The answer tells of the file with this content, and leads to it."""
    digest = sha256(content).hexdigest()
    assert (answer["name"], answer["bytes"], answer["sha256"]) == (name, len(content), digest)
    caller.receive(answer, path)
    assert _digest(path) == digest


@pytest.mark.parametrize("create", ["IssueCreateIssueAttachment", "IssueCreateIssueCommentAttachment", "RepoCreateReleaseAttachment"])
def test_an_attachment(caller: Caller, targets: dict[str, dict[str, int]], tmp_path: Path, create: str) -> None:
    (path := tmp_path / NAME).write_bytes(CONTENT)
    to = REPO | targets[create]

    created = caller.agent.op(WRITE, create, **to, attachment=caller.send(path))
    renamed = caller.agent.op(WRITE, create, **to, attachment=caller.send(path), name="other.zip")

    assert (created["name"], renamed["name"]) == (NAME, "other.zip")
    for attachment in (created, renamed):
        assert _gitea("GET", attachment["browser_download_url"]).content == CONTENT
    download = create.replace("Create", "Download", 1)
    answer = caller.agent.op(READ, download, **to, attachment_id=created["id"])
    _same(caller, answer, tmp_path / "back", CONTENT, NAME)


def _png() -> bytes:
    """A picture that no other call has, 64x64."""
    rows = b"".join(b"\0" + os.urandom(64 * 3) for _ in range(64))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


@pytest.mark.parametrize(
    ("operation", "params", "owner"),
    [
        ("UserUpdateAvatar", {}, "/api/v1/user"),
        ("OrgUpdateAvatar", {"org": ORG}, f"/api/v1/orgs/{ORG}"),
        ("RepoUpdateAvatar", REPO, PATH),
    ],
)
def test_an_avatar(caller: Caller, tmp_path: Path, operation: str, params: dict[str, str], owner: str) -> None:
    (path := tmp_path / "avatar.png").write_bytes(_png())

    assert caller.agent.op(WRITE, operation, **params, image=caller.send(path)) == {"status": "ok"}

    assert _gitea("GET", _gitea("GET", owner).json()["avatar_url"]).content == path.read_bytes()


def _commit(path: str, content: bytes) -> None:
    _gitea("POST", f"{PATH}/contents/{path}", json={"content": base64.b64encode(content).decode()})


@pytest.fixture(scope="module")
def committed(repo: None) -> dict[str, bytes]:
    """The files of the repository: one in git, and one in LFS with its pointer in git."""
    large = b"LFS" + CONTENT
    oid = sha256(large).hexdigest()
    objects = [{"oid": oid, "size": len(large)}]
    login = base64.b64encode(f"{ADMIN_USER}:{TEST_GITEA['GITEA_TOKEN']}".encode()).decode()
    lfs = dict.fromkeys(("Accept", "Content-Type"), "application/vnd.git-lfs+json")
    lfs["Authorization"] = f"Basic {login}"
    batch = _gitea(
        "POST", f"/{ADMIN_USER}/{REPO['repo']}.git/info/lfs/objects/batch", headers=lfs,
        json={"operation": "upload", "transfers": ["basic"], "objects": objects},
    )
    upload = batch.json()["objects"][0]["actions"]["upload"]
    httpx2.put(upload["href"], headers=upload.get("header", {}), content=large).raise_for_status()
    pointer = f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(large)}\n"
    _commit("dir/large.bin", pointer.encode())
    _commit("dir/small.bin", CONTENT)
    return {"dir/large.bin": large, "dir/small.bin": CONTENT}


@pytest.mark.parametrize("filepath", ["dir/small.bin", "dir/large.bin"])
def test_a_file_of_a_repository(
    caller: Caller, committed: dict[str, bytes], tmp_path: Path, filepath: str
) -> None:
    answer = caller.agent.op(READ, "RepoGetRawFileOrLFS", **REPO, filepath=filepath, ref="main")

    _same(caller, answer, tmp_path / "back", committed[filepath], filepath.rpartition("/")[2])


def test_no_answer_has_the_content_of_a_file(agent: AgentSimulator, committed: dict[str, bytes]) -> None:
    """The metadata suffice to change the file, and its content comes as a file."""
    path, old, new = "dir/text", "the 1st content", "the 2nd content"
    secrets = [text for content in (old, new) for text in (content, base64.b64encode(content.encode()).decode())]

    def call(group: str, operation: str, **params: Any) -> Any:
        answer = agent.op(group, operation, **REPO, **params)
        told = json.dumps(answer)
        assert not [secret for secret in ('"encoding"', *secrets) if secret in told], operation
        return answer

    created = call(WRITE, "RepoCreateFile", filepath=path, content=old)["content"]
    entry = call(READ, "RepoGetContents", filepath=path)
    assert (entry["name"], entry["path"], entry["type"], entry["size"]) == ("text", path, "file", len(old))
    everything = "lfs_metadata,commit_metadata,commit_message"
    extended = call(READ, "RepoGetContentsExt", filepath=path, includes=everything)["file_contents"]
    listed = next(row for row in call(READ, "RepoGetDirContents", filepath="dir") if row["path"] == path)
    call(READ, "RepoGetContentsList")
    call(READ, "RepoGetContentsExt")
    assert {row["sha"] for row in (created, entry, extended, listed)} == {entry["sha"]}
    with pytest.raises(ToolError, match="^includes: file_content is not taken"):
        agent.op(READ, "RepoGetContentsExt", **REPO, filepath=path, includes="file_content")

    updated = call(WRITE, "RepoUpdateFile", filepath=path, content=new, sha=entry["sha"])["content"]
    assert updated["sha"] == call(READ, "RepoGetContents", filepath=path)["sha"] != entry["sha"]
    assert file_text(agent, **REPO, filepath=path) == new

    change = {"files": [{"operation": "update", "path": path, "content": old, "sha": updated["sha"]}]}
    for group, operation, branches in [
        (WRITE, "RepoChangeFiles", {"new_branch": "changed"}),
        (DELETE, "RepoChangeAndDeleteFiles", {"new_branch": "changed-too"}),
        ("gitea_execute", "RepoForcePushFiles", {"branch": "main", "new_branch": "changed"}),
    ]:
        (changed,) = call(group, operation, **change, **branches)["files"]
        assert (changed["path"], changed["sha"]) == (path, entry["sha"])


def test_what_is_not_a_plain_file_keeps_what_it_leads_to(agent: AgentSimulator, committed: dict[str, bytes]) -> None:
    link = "diff --git a/link b/link\nnew file mode 120000\n--- /dev/null\n+++ b/link\n@@ -0,0 +1 @@\n+dir/small.bin\n\\ No newline at end of file\n"
    agent.op(WRITE, "RepoApplyDiffPatch", **REPO, content=link)
    large = committed["dir/large.bin"]
    in_lfs = (sha256(large).hexdigest(), len(large))

    for operation, params in [("RepoGetContents", {}), ("RepoGetContentsExt", {"includes": "lfs_metadata"})]:
        entries = [agent.op(READ, operation, **REPO, filepath=path, **params) for path in ("link", "dir/large.bin")]
        symlink, pointer = (entry.get("file_contents", entry) for entry in entries)
        assert (symlink["type"], symlink["target"]) == ("symlink", "dir/small.bin")
        assert (pointer["lfs_oid"], pointer["lfs_size"]) == in_lfs


def test_a_blob_without_a_path(caller: Caller, tmp_path: Path) -> None:
    """Only its SHA leads to it, so no other operation gets it."""
    git = ("git", "-C", f"/data/git/repositories/{ADMIN_USER}/{REPO['repo']}.git")
    key, large = (
        in_container(*git, "hash-object", "-w", "--stdin", stdin=text).strip() for text in ("a key\n", "x" * (10 * MIB + 1))
    )
    in_container(*git, "update-ref", "refs/tags/key", key)

    (ref,) = caller.agent.op(READ, "RepoListGitRefs", **REPO, ref="tags/key")
    assert (ref["object"]["type"], ref["object"]["sha"]) == ("blob", key)
    with pytest.raises(ToolError, match="^API 404 "):
        caller.agent.op(READ, "RepoGetRawFileOrLFS", **REPO, filepath="key", ref="key")
    _same(caller, caller.agent.op(READ, "GetBlob", **REPO, sha=key), tmp_path / "back", b"a key\n", key)
    with pytest.raises(ToolError, match=f"^the blob has {10 * MIB + 1} bytes, more than Gitea gives out"):
        caller.agent.op(READ, "GetBlob", **REPO, sha=large)


def test_an_archive(caller: Caller, committed: dict[str, bytes], tmp_path: Path) -> None:
    answer = caller.agent.op(READ, "RepoGetArchive", **REPO, archive="main.zip")

    archive = _gitea("GET", f"{PATH}/archive/main.zip").content
    _same(caller, answer, tmp_path / "back", archive, f"{REPO['repo']}-main.zip")
    with zipfile.ZipFile(tmp_path / "back") as packed:
        assert packed.read(f"{REPO['repo']}/dir/small.bin") == CONTENT


@pytest.fixture(scope="module")
def artifact(repo: None) -> int:
    """The id of an artifact, which only a runner could upload."""
    stored = f"tests/{REPO['repo']}.zip"
    script = 'mkdir -p "$(dirname "$1")" && base64 -d > "$1"'
    path = f"/data/gitea/actions_artifacts/{stored}"
    in_container("sh", "-c", script, "sh", path, stdin=base64.b64encode(CONTENT).decode())
    repo_id = _gitea("GET", PATH).json()["id"]
    (id_,) = sql(
        "INSERT INTO action_artifact"
        " (run_id, repo_id, storage_path, content_encoding, artifact_path, artifact_name, status)"
        f" VALUES (0, {repo_id}, '{stored}', 'application/zip', 'build.zip', 'build', 2) RETURNING id;"
    )
    return int(id_)


def test_an_artifact(caller: Caller, artifact: int, tmp_path: Path) -> None:
    answer = caller.agent.op(READ, "DownloadArtifact", **REPO, artifact_id=artifact)

    _same(caller, answer, tmp_path / "back", CONTENT, "build.zip")


def test_a_refusal_of_gitea_is_an_error(
    caller: Caller, targets: dict[str, dict[str, int]], tmp_path: Path
) -> None:
    issue = targets["IssueCreateIssueAttachment"]
    (large := tmp_path / "large.zip").write_bytes(CONTENT * 100)
    (program := tmp_path / "program.exe").write_bytes(CONTENT)
    (text := tmp_path / "avatar.png").write_bytes(CONTENT)

    for group, operation, params, why in [
        (WRITE, "IssueCreateIssueAttachment", {"index": 999, "attachment": large}, "^API 404 POST "),
        (WRITE, "IssueCreateIssueAttachment", issue | {"attachment": program}, "^API 422 POST .*forbidden file extension"),
        (WRITE, "RepoUpdateAvatar", {"image": text}, "^API 500 POST .*unknown format"),
        (READ, "IssueDownloadIssueAttachment", issue | {"attachment_id": 999_999}, "^API 404 GET "),
        (READ, "RepoGetRawFileOrLFS", {"filepath": "none"}, "^API 404 GET "),
        (READ, "RepoGetArchive", {"archive": "none.zip"}, "^API 404 GET "),
        # Gitea names this answer as a file, so only its status tells.
        (READ, "RepoGetArchive", {"archive": "main.zip", "path": ["none"]}, "^API 400 GET .*path doesn't exist"),
        (READ, "DownloadArtifact", {"artifact_id": 999_999}, "^API 404 GET "),
    ]:
        given = {name: caller.send(p) if isinstance(p, Path) else p for name, p in params.items()}
        with pytest.raises(ToolError, match=why):
            caller.agent.op(group, operation, **REPO, **given)


# -- In this process: what goes over the wire, and what stays in the memory --


class Gateway:
    """Another address of the test Gitea, which notes each request and the token that it has."""

    def __init__(self, called: Callable[[], str]) -> None:
        """Gitea is told that its host is `called()`, and leads the caller there."""
        seen: list[tuple[str, str | None]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                seen.append((self.path.partition("?")[0], self.headers.get("Authorization")))
                headers = dict(self.headers.items()) | {"Host": called()}
                answer = httpx2.get(f"{TEST_GITEA['GITEA_URL']}{self.path}", headers=headers)
                self.send_response(answer.status_code)
                for name in ("Location", "Content-Type", "Content-Disposition"):
                    if name in answer.headers:
                        self.send_header(name, answer.headers[name])
                self.send_header("Content-Length", str(len(answer.content)))
                self.end_headers()
                self.wfile.write(answer.content)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self.seen = seen
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.host = f"127.0.0.1:{self.server.server_port}"

    def __enter__(self) -> Self:
        threading.Thread(target=self.server.serve_forever).start()
        return self

    def __exit__(self, *_: object) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_the_token_goes_only_to_the_address_of_the_settings(
    targets: dict[str, dict[str, int]], artifact: int, tmp_path: Path
) -> None:
    issue = f"{PATH}/issues/{targets['IssueCreateIssueAttachment']['index']}/assets"
    attached = _gitea("POST", issue, files={"attachment": ("a.zip", CONTENT)}).json()
    token = f"token {TEST_GITEA['GITEA_TOKEN']}"

    with Gateway(lambda: public.host) as public, Gateway(lambda: public.host) as own:
        settings = Settings(gitea_url=f"http://{own.host}", gitea_token=TEST_GITEA["GITEA_TOKEN"])
        with agent_session(GiteaClient(settings=settings)) as agent:
            answers = [
                agent.op(READ, "DownloadArtifact", **REPO, artifact_id=artifact),
                agent.op(
                    READ, "IssueDownloadIssueAttachment",
                    **REPO, **targets["IssueCreateIssueAttachment"], attachment_id=attached["id"],
                ),
            ]
            told = agent.op(
                READ, "IssueGetIssueAttachment",
                **REPO, **targets["IssueCreateIssueAttachment"], attachment_id=attached["id"],
            )

    assert told["browser_download_url"] == f"http://{public.host}/attachments/{attached['uuid']}"
    assert {answer["sha256"] for answer in answers} == {sha256(CONTENT).hexdigest()}
    zipped = f"{PATH}/actions/artifacts/{artifact}/zip"
    metadata = f"{issue}/{attached['id']}"
    assert public.seen == [(f"{zipped}/raw", None)]
    assert own.seen == [
        (path, token) for path in (zipped, metadata, f"/attachments/{attached['uuid']}", metadata)
    ]


def test_a_large_file_does_not_fill_the_memory(
    agent: AgentSimulator, targets: dict[str, dict[str, int]], tmp_path: Path
) -> None:
    size = 64 * MIB
    release = targets["RepoCreateReleaseAttachment"]
    path = tmp_path / "large.bin"
    with path.open("wb") as file:
        file.write(CONTENT)
        file.truncate(size)

    peaks = []
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        sent = agent.op(WRITE, "RepoCreateReleaseAttachment", **REPO, **release, attachment={"file": path.as_uri()})
        peaks.append(tracemalloc.get_traced_memory()[1] - before)
        tracemalloc.reset_peak()
        answer = agent.op(READ, "RepoDownloadReleaseAttachment", **REPO, **release, attachment_id=sent["id"])
        peaks.append(tracemalloc.get_traced_memory()[1] - before)
    finally:
        tracemalloc.stop()

    returned = Path.from_uri(answer["file"])
    assert (sent["size"], answer["bytes"]) == (size, size)
    assert _digest(returned) == answer["sha256"] == _digest(path)
    returned.unlink()
    path.unlink()
    assert max(peaks) < 4 * MIB, f"sending took {peaks[0]} bytes, getting {peaks[1]}"
