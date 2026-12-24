"""Unit tests for the non-blocking wait tools (`*_wait_start` / `_poll` / `_cancel`).

Each scenario runs inside a single `asyncio.run(flow())` so the background
poll task spawned by `*_wait_start` survives across the follow-up
`*_wait_poll`. Unlike test_waiters.py we do NOT patch `asyncio.sleep` -
the background task needs a real event loop yield; with `interval=0.01`
each scenario finishes in tens of milliseconds.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from waiter_fixtures import (
    RUN_JOBS_PATH,
    RUN_PATH,
    job_payload,
    make_handler,
    run_payload,
    seed,
    seed_run_script,
    tools_state,
)

import gitea_mcp.tools as tools_mod
from gitea_mcp import server
from gitea_mcp.wait_registry import WAIT_REGISTRY


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    with tools_state(monkeypatch):
        WAIT_REGISTRY.clear()
        yield
        WAIT_REGISTRY.clear()


async def _start_run(**overrides):
    """Start a run wait against the seeded fixture run."""
    return await tools_mod.workflow_runs_wait_start(
        owner="me", repo="proj", run_id=42, interval=0.01, **overrides,
    )


async def _cleanup(wait_id: str) -> None:
    handle = WAIT_REGISTRY.get(wait_id)
    if handle and handle.task and not handle.task.done():
        handle.task.cancel()
        try:
            await handle.task
        except asyncio.CancelledError:
            # no-report: the expected outcome of the cancel this helper issues
            pass


# ── start / poll / cancel ────────────────────────────────────────────────────


class TestWaitStartPoll:
    def test_terminal_on_first_poll_returns_enriched_snapshot(self):
        scripts = {
            RUN_PATH: [(200, run_payload(42, "completed", "success"))],
            RUN_JOBS_PATH: [(200, {"jobs": [job_payload(7, "completed", "success")]})],
        }
        seed(make_handler(scripts))

        snap = asyncio.run(tools_mod.workflow_runs_wait_start(
            owner="me", repo="proj", run_id=42, interval=0.01,
        ))
        assert snap["terminated"] is True
        assert snap["timed_out"] is False
        assert snap["status"] == "success"
        assert snap["kind"] == "run"
        assert snap["wait_id"].startswith("wr-")
        assert snap["resource_uri"] == f"gitea://waits/{snap['wait_id']}"
        assert snap["polls"] == 1
        assert isinstance(snap["jobs"], list) and len(snap["jobs"]) == 1
        handle = WAIT_REGISTRY.get(snap["wait_id"])
        assert handle is not None and handle.task is None

    def test_max_block_waits_for_terminal(self):
        seed_run_script(("in_progress", None), ("completed", "success"), jobs=[])

        async def flow():
            start = await _start_run()
            poll = await tools_mod.workflow_runs_wait_poll(
                start["wait_id"], max_block=5.0,
            )
            return start, poll

        start, poll = asyncio.run(flow())
        assert start["status"] == "in_progress"
        assert poll["terminated"] is True
        assert poll["status"] == "success"
        statuses = [t["to"] for t in poll["transitions"]]
        assert "in_progress" in statuses and "success" in statuses

    def test_max_block_times_out_returns_partial(self):
        seed_run_script(("in_progress", None))

        async def flow():
            start = await _start_run(include_jobs=False)
            poll = await tools_mod.workflow_runs_wait_poll(
                start["wait_id"], max_block=0.05,
            )
            await _cleanup(start["wait_id"])
            return poll

        poll = asyncio.run(flow())
        assert poll["timed_out"] is True
        assert poll["terminated"] is False
        assert poll["status"] == "in_progress"

    def test_initial_poll_failure_marks_error(self):
        seed(make_handler({}))  # everything 404
        snap = asyncio.run(_start_run())
        assert snap["terminated"] is False
        assert "initial poll failed" in snap["error"]
        assert WAIT_REGISTRY.get(snap["wait_id"]).task is None

    @pytest.mark.parametrize("start", [tools_mod.workflow_runs_wait_start, tools_mod.workflow_jobs_wait_start])
    def test_initial_poll_bug_closes_handle(self, start):
        def broken_read(request):
            raise TypeError("broken initial read")

        seed(broken_read)
        with pytest.raises(TypeError, match="broken initial read"):
            asyncio.run(start("me", "proj", 42))
        (handle,) = WAIT_REGISTRY.all_handles()
        assert "broken initial read" in handle.error
        assert handle.done_event.is_set()
        assert WAIT_REGISTRY.reap_old(now=float("inf")) == 1

    @pytest.mark.parametrize("background", [False, True])
    def test_enrichment_bug_preserves_terminal_snapshot(self, monkeypatch, caplog, background):
        steps = [("completed", "success")]
        if background:
            steps.insert(0, ("queued", None))
        seed_run_script(*steps)

        def broken_jobs(*args):
            raise TypeError("broken jobs decoder")

        monkeypatch.setattr(tools_mod, "_fetch_run_jobs_slim", broken_jobs)

        async def flow():
            snap = await _start_run()
            return await tools_mod.workflow_runs_wait_poll(snap["wait_id"], max_block=2)

        poll = asyncio.run(flow())
        assert poll["terminated"] and poll["status"] == "success"
        assert "broken jobs decoder" in poll["enrichment_error"]
        assert any(r.exc_info and str(r.exc_info[1]) == "broken jobs decoder" for r in caplog.records)

    def test_cancel_running_marks_cancelled(self):
        seed_run_script(("in_progress", None))

        async def flow():
            start = await _start_run(include_jobs=False)
            return await tools_mod.workflow_runs_wait_cancel(start["wait_id"])

        snap = asyncio.run(flow())
        assert snap["error"] == "cancelled"
        assert snap["terminated"] is False

    def test_unknown_and_wrong_kind_raise(self):
        seed_run_script(("in_progress", None))

        async def flow():
            with pytest.raises(ValueError, match="Unknown wait_id"):
                await tools_mod.workflow_runs_wait_poll("wr-nope")
            start = await _start_run(include_jobs=False)
            with pytest.raises(ValueError, match="is a run wait, not job"):
                await tools_mod.workflow_jobs_wait_poll(start["wait_id"])
            await _cleanup(start["wait_id"])

        asyncio.run(flow())


# ── resilience: budget and lifetime ──────────────────────────────────────────


class TestWaitResilience:
    def test_background_bug_wakes_pollers_without_retry(self, monkeypatch, caplog):
        seed_run_script(("queued", None))

        def broken_fetch(*args):
            raise TypeError("broken run decoder")

        async def flow():
            start = await _start_run()
            monkeypatch.setattr(tools_mod, "_fetch_run_slim", broken_fetch)
            handle = WAIT_REGISTRY.get(start["wait_id"])
            with pytest.raises(TypeError, match="broken run decoder"):
                await handle.task
            assert any(r.exc_info and str(r.exc_info[1]) == "broken run decoder" for r in caplog.records)
            return await tools_mod.workflow_runs_wait_poll(start["wait_id"], max_block=0.1)

        poll = asyncio.run(flow())
        assert "broken run decoder" in poll["error"]
        assert "poll_failures" not in poll
        assert not poll["timed_out"]

    @pytest.mark.parametrize("reply, reason", [
        ((502, {"message": "bad gateway"}), "502"),
        ((200, ""), "empty response body"),
    ])
    def test_transient_poll_failure_recovers(self, reply, reason):
        seed_run_script(
            ("in_progress", None), ("completed", "success"),
            jobs=[], extra=[reply],
        )

        async def flow():
            start = await _start_run()
            return await tools_mod.workflow_runs_wait_poll(
                start["wait_id"], max_block=5.0,
            )

        poll = asyncio.run(flow())
        assert poll["terminated"] is True
        assert poll["status"] == "success"
        assert poll["poll_failures"] == 1
        assert reason in poll["last_poll_error"]

    def test_consecutive_failures_exhaust_budget(self):
        # The 502 is the last item, so it repeats forever.
        seed_run_script(
            ("in_progress", None), extra=[(502, {"message": "bad gateway"})],
        )

        async def flow():
            start = await _start_run(max_poll_failures=2, include_jobs=False)
            return await tools_mod.workflow_runs_wait_poll(
                start["wait_id"], max_block=5.0,
            )

        poll = asyncio.run(flow())
        assert poll["terminated"] is False
        assert poll["timed_out"] is False
        assert "2 consecutive failures" in poll["error"]
        assert poll["poll_failures"] == 2

    def test_max_lifetime_marks_timed_out(self):
        seed_run_script(("in_progress", None))

        async def flow():
            start = await _start_run(max_lifetime=0.05, include_jobs=False)
            return await tools_mod.workflow_runs_wait_poll(
                start["wait_id"], max_block=5.0,
            )

        poll = asyncio.run(flow())
        assert poll["timed_out"] is True
        assert poll["terminated"] is False
        assert "max_lifetime" in poll["error"]


# ── waits_list and dispatch ──────────────────────────────────────────────────


class TestWaitsListAndDispatch:
    def test_waits_list_filters(self):
        seed_run_script(("completed", "success"), jobs=[])

        async def flow():
            await _start_run()
            return (
                await tools_mod.waits_list(),
                await tools_mod.waits_list(kind="run", terminated=True),
                await tools_mod.waits_list(kind="job"),
            )

        all_waits, run_waits, job_waits = asyncio.run(flow())
        assert len(all_waits) == 1
        assert len(run_waits) == 1
        assert run_waits[0]["run_id"] == 42
        assert run_waits[0]["timed_out"] is False
        assert job_waits == []
        with pytest.raises(ValueError, match="kind must be"):
            asyncio.run(tools_mod.waits_list(kind="pipeline"))

    def test_dispatch_through_meta_tool_path(self):
        """`_dispatch` awaits waiter coroutines and rejects ctx injection via
        params."""
        seed_run_script(("completed", "success"), jobs=[])

        async def flow():
            snap = await server._dispatch(
                "WorkflowRunsWaitStart",
                "gitea_read",
                {"owner": "me", "repo": "proj", "run_id": 42, "interval": 0.01},
            )
            poll = await server._dispatch(
                "WorkflowRunsWaitPoll", "gitea_read",
                {"wait_id": snap["wait_id"]},
            )
            return snap, poll

        snap, poll = asyncio.run(flow())
        assert snap["status"] == "success"
        assert poll["wait_id"] == snap["wait_id"]

        result = asyncio.run(server._dispatch(
            "WorkflowRunsWait", "gitea_read",
            {"owner": "me", "repo": "proj", "run_id": 42, "ctx": "evil"},
        ))
        assert "ctx" in result["error"]

    def test_wrong_group_hint(self):
        seed(make_handler({}))
        result = asyncio.run(server._dispatch(
            "WorkflowRunsWaitStart", "gitea_execute",
            {"owner": "me", "repo": "proj", "run_id": 42},
        ))
        assert "belongs to 'gitea_read'" in result["error"]

    def test_resource_returns_snapshot_json(self):
        seed_run_script(("completed", "success"), jobs=[])

        async def flow():
            snap = await _start_run()
            handle = WAIT_REGISTRY.get(snap["wait_id"])
            return json.loads(json.dumps(handle.snapshot(), default=str))

        data = asyncio.run(flow())
        assert data["status"] == "success"
        assert data["kind"] == "run"
