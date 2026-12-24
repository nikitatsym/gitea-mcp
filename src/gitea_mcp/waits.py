"""Waiting for CI."""

import math
import time
from typing import Annotated, Any

from mcp_plinth import UNSET, ToolError, Unset, wait_until_done
from pydantic import Field

from .core import get_client, gitea_read, server
from .prepare import slim_job, slim_workflow_run

# "waiting" is a run held for approval: only a person or another call moves it on. A run blocked
# by another one is "pending" and goes on by itself.
_ENDED = frozenset({"completed", "waiting"})

# Seconds. A push creates its runs at once, even if no runner is free to take them.
_START_LIMIT = 60.0


@server.op(gitea_read)
async def workflow_runs_wait(
    owner: str,
    repo: str,
    run_id: Annotated[int, Field(description="The `id` of a run, not its run_number.")]
    | Unset = UNSET,
    head_sha: Annotated[
        str,
        Field(
            pattern=r"^([0-9a-f]{40}|[0-9a-f]{64})$",
            description="A full commit hash: waits for its runs to appear and for all of them to end.",
        ),
    ]
    | Unset = UNSET,
    log_tail: Annotated[
        int, Field(ge=0, description="Last lines of the log of each failed job; 0 for no logs.")
    ] = 100,
) -> dict[str, Any]:
    """Wait up to 9 minutes for CI to end, by run or by commit; pass one of the two.

    `result` lists the runs, `enrichment` has their jobs and the logs of the failed jobs. If
    `finished` is false, call again with the same parameters. A commit that starts no workflow
    within a minute ends the wait with an empty `result`. A run with the status `waiting` also
    ends it: the run is held until ApproveWorkflowRun."""
    if (run_id is UNSET) == (head_sha is UNSET):
        raise ToolError("pass either run_id or head_sha")
    client = get_client()
    base = f"/repos/{owner}/{repo}"
    empty_since = math.inf

    def poll() -> list[dict[str, Any]]:
        nonlocal empty_since
        if run_id is not UNSET:
            return [slim_workflow_run(client.get(f"{base}/actions/runs/{run_id}"))]
        runs = client.paginate(f"{base}/actions/runs", {"head_sha": head_sha}, "workflow_runs")
        if not runs and empty_since == math.inf:
            client.get(f"{base}/git/commits/{head_sha}")  # an unknown commit is an error, not a wait
            empty_since = time.monotonic()
        return [slim_workflow_run(run) for run in runs]

    def nothing_started(runs: list[dict[str, Any]] | None) -> bool:
        return runs == [] and time.monotonic() - empty_since >= _START_LIMIT

    def done(runs: list[dict[str, Any]]) -> bool:
        return nothing_started(runs) or (runs != [] and all(r["status"] in _ENDED for r in runs))

    def hint(runs: list[dict[str, Any]] | None) -> str | None:
        if not nothing_started(runs):
            return None
        return (
            f"No workflow has started on this commit in {_START_LIMIT:g} s: there is no CI result, "
            "and waiting longer will not bring one. The repository may have no CI for such a push."
        )

    def add_jobs(runs: list[dict[str, Any]], extras: dict[str, Any]) -> None:
        jobs = extras["jobs"] = []
        for run in runs:
            found = client.paginate(f"{base}/actions/runs/{run['id']}/jobs", items="jobs")
            jobs += [slim_job(job) for job in found]
        if log_tail:
            logs = extras["failed_logs"] = {}
            for job in jobs:
                if job["conclusion"] == "failure":
                    text = client.get_text(f"{base}/actions/jobs/{job['id']}/logs")
                    logs[job["id"]] = "\n".join(text.splitlines()[-log_tail:])

    return await wait_until_done(
        poll=poll,
        done=done,
        enrich=add_jobs,
        hint=hint,
    )
