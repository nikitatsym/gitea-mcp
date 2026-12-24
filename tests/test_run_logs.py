"""get_workflow_run_logs: the run's zip archive, unpacked into text per log file."""

from __future__ import annotations

import io
import zipfile
from collections.abc import Callable, Iterator

import httpx2
import pytest
from conftest import Crash, agent_session, mock_client
from mcp_plinth import ToolError

from gitea_mcp import tools

LOGS_PATH = "/repos/me/proj/actions/runs/42/logs"
MIB = 2**20

Handler = Callable[[httpx2.Request], httpx2.Response]


def _archive(*entries: tuple[str, str | bytes], compression: int = zipfile.ZIP_STORED) -> bytes:
    """A zip of the entries; stored by default, so tests can corrupt entry bytes in place."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compression) as zf:
        for name, payload in entries:
            zf.writestr(name, payload)
    return buf.getvalue()


def _serve(archive: bytes) -> Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == f"/api/v1{LOGS_PATH}"
        return httpx2.Response(200, content=archive, headers={"content-type": "application/zip"})

    return handler


def _run_logs(handler: Handler, **params) -> list[dict[str, str]]:
    with agent_session(mock_client(handler)) as agent:
        return agent.op(
            "gitea_read", "GetWorkflowRunLogs", owner="me", repo="proj", run_id=42, **params
        )


def _failure(handler: Handler, kind: type[Exception]) -> str:
    with agent_session(mock_client(handler)) as agent, pytest.raises(kind) as failure:
        agent.text("gitea_read", "GetWorkflowRunLogs", owner="me", repo="proj", run_id=42)
    return str(failure.value)


def _refusal(handler: Handler) -> str:
    return _failure(handler, ToolError)


def _crash(handler: Handler) -> str:
    """The last line of the traceback, which must not have the token of the server."""
    text = _failure(handler, Crash)
    assert "test-token" not in text
    return text.splitlines()[-1]


def test_each_log_file_comes_back_as_text_under_giteas_name():
    server = _serve(_archive(
        ("ci-build-101.log", "compiling\nbuilt\n"),
        ("ci-test (ubuntu_latest)-102.log", "ran 3 tests\n"),
    ))

    assert _run_logs(server) == [
        {"file": "ci-build-101.log", "log": "compiling\nbuilt"},
        {"file": "ci-test (ubuntu_latest)-102.log", "log": "ran 3 tests"},
    ]


def test_filter_then_tail_apply_to_each_file_separately():
    server = _serve(_archive(
        ("ci-build-101.log", "ok 1\nERROR one\nok 2\nerror two\nok 3\n"),
        ("ci-test-102.log", "error three\nok 4\n"),
    ))

    assert [entry["log"] for entry in _run_logs(server, filter="error", tail=1)] == [
        "error two",
        "error three",
    ]


def test_tail_zero_keeps_every_line():
    server = _serve(_archive(("ci-build-101.log", "a\nb\nc\n")))

    assert _run_logs(server, tail=0)[0]["log"] == "a\nb\nc"


@pytest.mark.filterwarnings("ignore:Duplicate name")
def test_files_sharing_a_name_are_read_one_by_one():
    server = _serve(
        _archive(("ci-matrix-__.log", "JOB SEVEN\n"), ("ci-matrix-__.log", "JOB EIGHT\n"))
    )

    assert [entry["log"] for entry in _run_logs(server)] == ["JOB SEVEN", "JOB EIGHT"]


def test_a_file_that_is_not_utf8_is_a_crash_naming_it():
    server = _serve(_archive(("ci-build-101.log", b"prefix\xffsuffix\n")))

    error = _crash(server)

    assert error.startswith("ValueError: run 42 of me/proj: log file 'ci-build-101.log': ")
    assert "can't decode byte 0xff" in error


def test_a_corrupt_file_is_a_crash_naming_it():
    archive = _archive(("ci-build-101.log", "intact log line\n"))

    error = _crash(_serve(archive.replace(b"intact", b"broken")))

    assert error.startswith("ValueError: run 42 of me/proj: log file 'ci-build-101.log': ")
    assert "Bad CRC-32" in error


def test_an_archive_that_is_not_a_zip_is_a_crash_naming_the_run():
    error = _crash(_serve(b"<html>proxy error</html>"))

    assert error.startswith("ValueError: run 42 of me/proj: the log archive is not a readable zip: ")


def test_a_run_without_logs_reports_giteas_404():
    error = _refusal(lambda request: httpx2.Response(404, json={"message": "logs not found"}))

    assert error.startswith(f"API 404 GET {LOGS_PATH}: ")
    assert "logs not found" in error


def test_an_archive_past_the_cap_is_refused_and_is_not_read_to_the_end(monkeypatch):
    monkeypatch.setattr(tools, "_RUN_LOGS_MAX_BYTES", MIB)
    sent: list[int] = []

    def body() -> Iterator[bytes]:
        for i in range(8):
            sent.append(i)
            yield b"x" * (MIB // 4)

    error = _refusal(lambda request: httpx2.Response(200, content=body()))

    assert error == (
        "run 42 of me/proj: the log archive exceeds the 1 MiB cap; "
        "read the jobs one by one with GetWorkflowJobLogs"
    )
    assert len(sent) < 8


def test_unpacked_logs_past_the_cap_together_are_refused(monkeypatch):
    monkeypatch.setattr(tools, "_RUN_LOGS_MAX_BYTES", MIB)
    # Each file stays under the cap; the two together do not.
    half = "a" * (MIB // 2 + 1)
    archive = _archive(
        ("ci-build-101.log", half), ("ci-test-102.log", half), compression=zipfile.ZIP_DEFLATED
    )
    assert len(archive) < MIB

    error = _refusal(_serve(archive))

    assert error == (
        "run 42 of me/proj: the unpacked log text exceeds the 1 MiB cap; "
        "read the jobs one by one with GetWorkflowJobLogs"
    )
