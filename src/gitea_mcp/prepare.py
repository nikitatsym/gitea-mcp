"""Shared response formatting and validation helpers."""

import os
import re
from collections.abc import Collection

from mcp_plinth import ToolError

_BRIEF_MAX = int(os.environ.get("MCP_GITEA_BRIEF_MAX", "100"))

_BRIEF_RE = re.compile(r"<brief>(.*?)</brief>", re.DOTALL)


def _extract_brief(body: str | None) -> str | None:
    """Extract <brief>...</brief> summary from body text."""
    if not body:
        return None
    m = _BRIEF_RE.search(body)
    return m.group(1).strip() if m else None


def validate_brief(body: str | None) -> None:
    """Raise ToolError if brief requirement is on and body lacks a valid <brief> tag."""
    if _BRIEF_MAX == 0:
        return
    if not body or not _BRIEF_RE.search(body):
        raise ToolError(
            "body must contain a <brief>one-line summary</brief> tag. "
            "Add it at the top of the body text."
        )
    brief = _extract_brief(body)
    if brief and len(brief) > _BRIEF_MAX:
        raise ToolError(
            f"<brief> too long: {len(brief)} chars, max {_BRIEF_MAX}. "
            "Keep it to a concise one-liner."
        )


# ── Slim functions ───────────────────────────────────────────────────────────


def slim_entries(data):
    """Leave the content of files out of the entries of a repository, wherever `data` holds them."""
    if isinstance(data, list):
        return [slim_entries(item) for item in data]
    if not isinstance(data, dict):
        return data
    # Only an entry has an encoding; `content` is also the name of the entry in the answer to a commit.
    if "encoding" in data:
        return {key: value for key, value in data.items() if key not in ("content", "encoding")}
    return {key: slim_entries(value) for key, value in data.items()}


def _repo_of(row: dict) -> dict:
    return {"repo": row["repository"]["full_name"] if row.get("repository") else None}


def _slim_issue(issue: dict, repo: bool) -> dict:
    """Strip an issue/PR to essential fields for list views."""
    return (_repo_of(issue) if repo else {}) | {
        "number": issue.get("number"),
        "title": issue.get("title"),
        "state": issue.get("state"),
        "brief": _extract_brief(issue.get("body")),
        "labels": [label["name"] for label in issue.get("labels") or []],
        "assignees": [a["login"] for a in issue.get("assignees") or []],
        "updated_at": issue.get("updated_at"),
    }


def slim_issues(data, repo: bool = False) -> list:
    """Apply _slim_issue to a list of issues/PRs; `repo` adds the repository of each."""
    if isinstance(data, list):
        return [_slim_issue(i, repo) for i in data]
    return data


def _slim_repo(repo: dict) -> dict:
    """Strip a repo to essential fields for list views."""
    return {
        "full_name": repo.get("full_name"),
        "description": repo.get("description"),
        "private": repo.get("private"),
        "fork": repo.get("fork"),
        "language": repo.get("language"),
        "stars_count": repo.get("stars_count"),
        "open_issues_count": repo.get("open_issues_count"),
        "default_branch": repo.get("default_branch"),
        "updated_at": repo.get("updated_at"),
    }


def slim_repos(data) -> list:
    if isinstance(data, list):
        return [_slim_repo(r) for r in data]
    return data


def _slim_release(release: dict) -> dict:
    """Strip a release to essential fields for list views."""
    keys = ("id", "tag_name", "name", "draft", "prerelease", "published_at")
    return {key: release.get(key) for key in keys}


def slim_releases(data) -> list:
    if isinstance(data, list):
        return [_slim_release(r) for r in data]
    return data


def _slim_notification(n: dict) -> dict:
    """Strip a notification to essential fields."""
    return {
        "id": n.get("id"),
        "repo": n["repository"]["full_name"] if n.get("repository") else None,
        "subject_type": n.get("subject", {}).get("type"),
        "subject_title": n.get("subject", {}).get("title"),
        "subject_url": n.get("subject", {}).get("url"),
        "unread": n.get("unread"),
        "updated_at": n.get("updated_at"),
    }


def slim_notifications(data) -> list:
    if isinstance(data, list):
        return [_slim_notification(n) for n in data]
    return data


def _slim_comment(c: dict) -> dict:
    """Strip a comment to essential fields."""
    return {
        "id": c.get("id"),
        "user": c["user"]["login"] if c.get("user") else None,
        "body": c.get("body"),
        "created_at": c.get("created_at"),
        "updated_at": c.get("updated_at"),
    }


def slim_comments(data) -> list:
    if isinstance(data, list):
        return [_slim_comment(c) for c in data]
    return data


def _slim_commit(c: dict, asked: Collection[str]) -> dict:
    """Strip a commit to essential fields and what the caller has asked for."""
    commit = c.get("commit", {})
    details = {
        "stat": ("stats", c.get("stats")),
        "files": ("files", c.get("files")),
        "verification": ("verification", commit.get("verification")),
    }
    return {
        "sha": c.get("sha"),
        "message": commit.get("message", "").split("\n")[0],
        "author": commit.get("author", {}).get("name"),
        "date": commit.get("author", {}).get("date"),
    } | dict(detail for name, detail in details.items() if name in asked)


def slim_commits(data, asked: Collection[str] = ()) -> list:
    """`asked` names the inputs of the operation that add something to a commit."""
    if isinstance(data, list):
        return [_slim_commit(c, asked) for c in data]
    return data


def slim_workflow_run(run: dict, repo: bool = False) -> dict:
    """Strip a workflow run to essential fields."""
    return (_repo_of(run) if repo else {}) | {
        "id": run.get("id"),
        "display_title": run.get("display_title"),
        "status": run.get("status"),
        "conclusion": run.get("conclusion"),
        "event": run.get("event"),
        "head_branch": run.get("head_branch"),
        "head_sha": run.get("head_sha"),
        "run_number": run.get("run_number"),
        "path": run.get("path"),
        "started_at": run.get("started_at"),
        "completed_at": run.get("completed_at"),
    }


def slim_workflow_runs(data, repo: bool = False):
    if isinstance(data, dict) and "workflow_runs" in data:
        return [slim_workflow_run(r, repo) for r in data["workflow_runs"]]
    if isinstance(data, list):
        return [slim_workflow_run(r, repo) for r in data]
    return data


def slim_job(job: dict, repo: bool = False) -> dict:
    """Strip a workflow job to essential fields."""
    # A job does not name its repository, but its run_url leads through it.
    return ({"run_url": job.get("run_url")} if repo else {}) | {
        "id": job.get("id"),
        "name": job.get("name"),
        "status": job.get("status"),
        "conclusion": job.get("conclusion"),
        "run_id": job.get("run_id"),
        "started_at": job.get("started_at"),
        "completed_at": job.get("completed_at"),
        "steps": [
            {"name": s.get("name"), "status": s.get("status"), "conclusion": s.get("conclusion")}
            for s in (job.get("steps") or [])
        ],
    }


def slim_jobs(data, repo: bool = False):
    if isinstance(data, dict) and "jobs" in data:
        return [slim_job(j, repo) for j in data["jobs"]]
    if isinstance(data, list):
        return [slim_job(j, repo) for j in data]
    return data
