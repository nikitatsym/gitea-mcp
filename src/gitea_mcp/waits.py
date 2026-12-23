"""Waiting for CI."""

from typing import Annotated, Any

from mcp_plinth import UNSET, Unset, wait_until_done
from pydantic import Field

from .core import get_client, gitea_read, server
from .prepare import slim_job, slim_workflow_run

# "waiting" is a run held for approval: only a person or another call moves it on. A run blocked
# by another one is "pending" and goes on by itself.
_ENDED = frozenset({"completed", "waiting"})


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
    `finished` is false, call again with the same parameters; an empty `result` then means that
    the commit has started no workflow so far. A run with the status `waiting` also ends the wait:
    it is held until ApproveWorkflowRun."""
    if (run_id is UNSET) == (head_sha is UNSET):
        raise ValueError("pass either run_id or head_sha")
    client = get_client()
    base = f"/repos/{owner}/{repo}"

    def poll() -> list[dict[str, Any]]:
        if run_id is not UNSET:
            return [slim_workflow_run(client.get(f"{base}/actions/runs/{run_id}"))]
        runs = client.paginate(f"{base}/actions/runs", {"head_sha": head_sha}, "workflow_runs")
        if not runs:
            client.get(f"{base}/git/commits/{head_sha}")  # an unknown commit is an error, not a wait
        return [slim_workflow_run(run) for run in runs]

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
        done=lambda runs: bool(runs) and all(run["status"] in _ENDED for run in runs),
        enrich=add_jobs,
    )
