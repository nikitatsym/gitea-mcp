"""The logs of CI from a real Gitea, for which the test stands in as the runner."""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from conftest import ADMIN_USER, TEST_GITEA, AgentSimulator, wait_for_workflow_run
from mcp_plinth import ToolError

pytestmark = pytest.mark.integration

READ = "gitea_read"
REPO = {"owner": ADMIN_USER, "repo": f"logs-{time.time_ns()}"}
WORKFLOW = """on: push
jobs:
  build:
    runs-on: logs
    steps: [{run: "true"}]
  test:
    runs-on: logs
    steps: [{run: "true"}]
"""
# Gitea cuts a line at 64 KiB, here inside the two bytes of a letter.
LONG = "x" + "\u0436" * 2**15
LINES = {"build": ["one", LONG, "Error: two", "three"], "test": ["ok"]}


class Runner:
    """Speaks the protocol of the runner in its JSON form."""

    def __init__(self, token: str) -> None:
        self._headers: dict[str, str] = {}
        about = {"name": "logs", "token": token, "version": "test", "labels": ["logs"]}
        runner = self._call("Register", about)["runner"]
        self._headers = {"x-runner-uuid": runner["uuid"], "x-runner-token": runner["token"]}

    def _call(self, method: str, message: dict[str, Any]) -> dict[str, Any]:
        url = f"{TEST_GITEA['GITEA_URL']}/api/actions/runner.v1.RunnerService/{method}"
        return httpx2.post(url, json=message, headers=self._headers, timeout=30).raise_for_status().json()

    def do_all(self) -> None:
        """Take the jobs one after another, each with its log from LINES."""
        for _ in LINES:
            task = self._call("FetchTask", {})["task"]
            now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            rows = [{"time": now, "content": line} for line in LINES[task["context"]["job"]]]
            self._call("UpdateLog", {"taskId": task["id"], "index": "0", "rows": rows, "noMore": True})
            state = {"id": task["id"], "result": "RESULT_SUCCESS", "startedAt": now, "stoppedAt": now}
            self._call("UpdateTask", {"state": state})


@pytest.fixture(scope="module")
def run(agent: AgentSimulator) -> Iterator[int]:
    agent.op("gitea_write", "CreateCurrentUserRepo", name=REPO["repo"], private=True, auto_init=True)
    try:
        token = agent.op("gitea_admin_write", "RepoCreateRunnerRegistrationToken", **REPO)["token"]
        runner = Runner(token)
        agent.op("gitea_write", "RepoCreateFile", **REPO, filepath=".gitea/workflows/ci.yml", content=WORKFLOW)
        started = wait_for_workflow_run(agent, REPO["owner"], REPO["repo"])
        with pytest.raises(ToolError, match="^API 404 "):
            agent.op(READ, "GetWorkflowRunLogs", **REPO, run=started["id"])
        runner.do_all()
        yield started["id"]
    finally:
        agent.op("gitea_delete", "RepoDelete", **REPO)


def _texts(log: str) -> list[str]:
    """The lines without the time that Gitea puts before each."""
    return [line.partition(" ")[2] for line in log.splitlines()]


CUT = "x" + "\u0436" * (2**15 - 1) + "\ufffd"


def test_a_line_that_gitea_has_cut_inside_a_letter(agent: AgentSimulator, run: int) -> None:
    logs = agent.op(READ, "GetWorkflowRunLogs", **REPO, run=run)
    assert {log["file"].split("-")[1]: _texts(log["log"]) for log in logs} == {
        "build": ["one", CUT, "Error: two", "three"],
        "test": ["ok"],
    }

    jobs = {job["name"]: job["id"] for job in agent.op(READ, "ListWorkflowRunJobs", **REPO, run=run)}
    log = agent.text(READ, "DownloadActionsRunJobLogs", **REPO, job_id=jobs["build"])
    assert _texts(log) == ["one", CUT, "Error: two", "three"]


def test_the_lines_that_are_asked_for(agent: AgentSimulator, run: int) -> None:
    logs = agent.op(READ, "GetWorkflowRunLogs", **REPO, run=run, tail=1)
    assert sorted(_texts(log["log"]) for log in logs) == [["ok"], ["three"]]
    jobs = {job["name"]: job["id"] for job in agent.op(READ, "ListWorkflowRunJobs", **REPO, run=run)}
    build = REPO | {"job_id": jobs["build"]}
    assert _texts(agent.text(READ, "DownloadActionsRunJobLogs", **build, filter="ERROR|one$")) == ["one", "Error: two"]
    assert _texts(agent.text(READ, "DownloadActionsRunJobLogs", **build, filter="ERROR|one$", tail=1)) == ["Error: two"]
