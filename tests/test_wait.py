"""WorkflowRunsWait: by run or by commit, until every run has ended."""

from __future__ import annotations

import functools
from typing import Any

import httpx2
import pytest
from conftest import agent_session, mock_client

from gitea_mcp import waits

SHA = "deadbeef" * 5
REPO = "/api/v1/repos/me/proj"


@pytest.fixture(autouse=True)
def _no_pauses(monkeypatch) -> None:
    quick = functools.partial(waits.wait_until_done, interval=0, limit=5)
    monkeypatch.setattr(waits, "wait_until_done", quick)


def _run(id_: int, status: str, conclusion: str | None = None) -> dict[str, Any]:
    return {"id": id_, "status": status, "conclusion": conclusion, "head_sha": SHA}


def _runs(*runs: dict[str, Any]) -> dict[str, Any]:
    return {"workflow_runs": list(runs), "total_count": len(runs)}


def _wait(script: dict[str, list[Any]], **params: Any) -> tuple[Any, list[str]]:
    """The answer and the requested paths; each path serves its answers in turn, then the last."""
    paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path.removeprefix(REPO)
        if request.url.params.get("page", "1") != "1":
            return httpx2.Response(200, json={"workflow_runs": [], "jobs": []})
        paths.append(path)
        if path not in script:
            return httpx2.Response(404, json={"message": f"no {path}"})
        answers = script[path]
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, str):
            return httpx2.Response(200, text=answer)
        return httpx2.Response(200, json=answer)

    with agent_session(mock_client(handler)) as agent:
        result = agent.outcome("gitea_read", "WorkflowRunsWait", owner="me", repo="proj", **params)
    text = result.content[0].text
    return (text if result.is_error else httpx2.Response(200, text=text).json()), paths


def test_a_run_is_awaited_and_its_failed_jobs_come_with_log_tails() -> None:
    script = {
        "/actions/runs/7": [_run(7, "in_progress"), _run(7, "completed", "failure")],
        "/actions/runs/7/jobs": [
            {"jobs": [{"id": 1, "conclusion": "success"}, {"id": 2, "conclusion": "failure"}]}
        ],
        "/actions/jobs/2/logs": ["one\ntwo\nthree\n"],
    }

    answer, paths = _wait(script, run=7, log_tail=2)

    assert answer["finished"] is True
    assert [(r["id"], r["conclusion"]) for r in answer["result"]] == [(7, "failure")]
    assert [job["id"] for job in answer["enrichment"]["jobs"]] == [1, 2]
    assert answer["enrichment"]["failed_logs"] == {"2": "two\nthree"}
    assert paths.count("/actions/runs/7") == 2


@pytest.mark.parametrize(
    ("log", "why"),
    [
        ({}, "API 404 GET /repos/me/proj/actions/jobs/2/logs: "),
        ({"/actions/jobs/2/logs": [httpx2.ReadTimeout("slow")]}, f"GET {REPO}/actions/jobs/2/logs failed: ReadTimeout: slow"),
    ],
)
def test_a_log_that_cannot_be_read_does_not_cost_those_of_the_other_jobs(log: dict[str, Any], why: str) -> None:
    script = {
        "/actions/runs/7": [_run(7, "completed", "failure")],
        "/actions/runs/7/jobs": [{"jobs": [{"id": i, "name": f"job{i}", "conclusion": "failure"} for i in (1, 2, 3, 4)]}],
        "/actions/jobs/1/logs": ["one"],
        "/actions/jobs/3/logs": ["three"],
    }

    answer, _ = _wait(script | log, run=7)

    assert answer["finished"] is True
    assert answer["enrichment"]["failed_logs"] == {"1": "one", "3": "three"}
    assert answer["enrichment_error"].startswith(f"no log of job 2 (job2): {why}")
    assert "; no log of job 4 (job4): API 404 GET /repos/me/proj/actions/jobs/4/logs: " in answer["enrichment_error"]


def test_a_commit_is_awaited_until_its_runs_appear_and_all_of_them_end() -> None:
    script = {
        "/actions/runs": [
            _runs(),
            _runs(_run(7, "completed", "success"), _run(8, "queued")),
            _runs(_run(7, "completed", "success"), _run(8, "completed", "success")),
        ],
        f"/git/commits/{SHA}": [{"sha": SHA}],
        "/actions/runs/7/jobs": [{"jobs": []}],
        "/actions/runs/8/jobs": [{"jobs": []}],
    }

    answer, paths = _wait(script, head_sha=SHA)

    assert answer["finished"] is True
    assert [r["id"] for r in answer["result"]] == [7, 8]
    assert "hint" not in answer
    assert paths.count("/actions/runs") == 3


def test_a_commit_that_starts_nothing_ends_the_wait_and_the_answer_says_so(monkeypatch) -> None:
    monkeypatch.setattr(waits, "_START_LIMIT", 0.2)
    script = {"/actions/runs": [_runs()], f"/git/commits/{SHA}": [{"sha": SHA}]}

    answer, paths = _wait(script, head_sha=SHA)

    assert (answer["finished"], answer["result"]) == (True, [])
    assert answer["hint"].startswith("No workflow has started on this commit in 0.2 s")
    assert paths.count("/actions/runs") > 1


def test_a_commit_that_gitea_does_not_have_is_an_error_at_once() -> None:
    answer, paths = _wait({"/actions/runs": [_runs()]}, head_sha=SHA)

    assert answer.startswith(f"API 404 GET /repos/me/proj/git/commits/{SHA}: ")
    assert paths == ["/actions/runs", f"/git/commits/{SHA}"]


def test_an_empty_answer_about_the_commit_is_an_error_at_once() -> None:
    answer, paths = _wait({"/actions/runs": [_runs()], f"/git/commits/{SHA}": [""]}, head_sha=SHA)

    assert answer.endswith(
        f"APIError: API 200 GET /repos/me/proj/git/commits/{SHA}: expected a JSON object, got an empty answer"
    )
    assert paths == ["/actions/runs", f"/git/commits/{SHA}"]


def test_a_run_held_for_approval_ends_the_wait() -> None:
    script = {
        "/actions/runs/7": [_run(7, "pending"), _run(7, "waiting")],
        "/actions/runs/7/jobs": [{"jobs": []}],
    }

    answer, _ = _wait(script, run=7)

    assert (answer["finished"], answer["result"][0]["status"]) == (True, "waiting")


@pytest.mark.parametrize("params", [{}, {"run": 7, "head_sha": SHA}])
def test_exactly_one_of_run_and_commit_is_needed(params) -> None:
    assert _wait({}, **params) == ("pass either run or head_sha", [])


def test_a_short_hash_is_refused() -> None:
    answer, paths = _wait({}, head_sha="deadbeef")

    assert "head_sha - String should match pattern" in answer
    assert paths == []
