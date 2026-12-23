"""Behaviour of the generated operations on a real Gitea: what was sent has taken effect.

Each call names its group, so an operation that moves to another group fails here.
"""

from __future__ import annotations

import base64
import subprocess
import time
from collections.abc import Iterator
from contextlib import ExitStack
from typing import Any

import httpx2
import pytest
from conftest import ADMIN_USER, TESTS_DIR, AgentSimulator
from mcp.server.mcpserver.exceptions import ToolError
from spec import CODEGEN

from gitea_mcp import waits

pytestmark = pytest.mark.integration

REPO = "behaviour-repo"
USER = "behaviour-user"
TARGET = {"owner": ADMIN_USER, "repo": REPO}
WORKFLOW = """on: push
jobs:
  check:
    runs-on: nobody
    steps:
      - run: echo checked
"""


def _find_user(agent: AgentSimulator, name: str) -> dict[str, Any] | None:
    found = agent.op("gitea_admin_read", "AdminSearchUsers", q=name)
    return next((user for user in found if user["login"] == name), None)


@pytest.fixture(scope="module")
def repo(agent: AgentSimulator) -> Iterator[None]:
    """A repository with a second user who may review in it."""
    if _find_user(agent, USER):
        agent.op("gitea_admin_write", "AdminDeleteUser", username=USER, purge=True)
    if agent.op("gitea_read", "RepoSearch", q=REPO):
        agent.call("delete_repo", **TARGET)
    with ExitStack() as cleanup:
        agent.call("create_repo", name=REPO, private=True, auto_init=True, default_branch="main")
        cleanup.callback(agent.call, "delete_repo", **TARGET)
        agent.op(
            "gitea_admin_write", "AdminCreateUser",
            username=USER, email=f"{USER}@test.local", password="Behaviour12345",
            full_name="Full Name", restricted=True, must_change_password=False,
        )
        cleanup.callback(
            agent.op, "gitea_admin_write", "AdminDeleteUser", username=USER, purge=True
        )
        agent.call("add_repo_collaborator", **TARGET, collaborator=USER, permission="write")
        yield


def test_the_copy_of_the_spec_is_that_of_the_image(gitea_instance: str) -> None:
    served = httpx2.get(f"{gitea_instance}/swagger.v1.json", timeout=60.0)

    assert served.content == (CODEGEN / "swagger.v1.json").read_bytes(), (
        "take a new copy with ./dev.py spec"
    )


@pytest.mark.usefixtures("repo")
def test_user_fields_are_set_and_only_the_given_ones_change(agent: AgentSimulator) -> None:
    created = _find_user(agent, USER)
    assert (created["full_name"], created["restricted"]) == ("Full Name", True)

    agent.op("gitea_admin_write", "AdminEditUser", username=USER, restricted=False)
    edited = _find_user(agent, USER)
    assert (edited["full_name"], edited["restricted"]) == ("Full Name", False)

    agent.op("gitea_admin_write", "AdminEditUser", username=USER, restricted=True, full_name="")
    edited = _find_user(agent, USER)
    assert (edited["full_name"], edited["restricted"]) == ("", True)


@pytest.fixture
def source_id() -> int:
    """An external authentication source; the API cannot make one."""
    gitea = ["docker", "compose", "-f", str(TESTS_DIR / "docker-compose.yml"), "exec", "-T"]
    gitea += ["-u", "git", "gitea", "gitea", "admin", "auth"]
    name = f"behaviour-{time.time_ns()}"
    options = ["--name", name, "--provider", "github", "--key", "k", "--secret", "s"]
    subprocess.run([*gitea, "add-oauth", *options], check=True, capture_output=True)
    listed = subprocess.run([*gitea, "list"], check=True, capture_output=True, text=True).stdout
    return next(int(line.split()[0]) for line in listed.splitlines() if name in line)


@pytest.mark.usefixtures("repo")
def test_a_user_moves_to_an_authentication_source_and_stays_there(
    agent: AgentSimulator, source_id: int
) -> None:
    agent.op(
        "gitea_admin_write", "AdminEditUser",
        username=USER, source_id=source_id, login_name="external",
    )
    agent.op("gitea_admin_write", "AdminEditUser", username=USER, location="here")

    user = _find_user(agent, USER)
    assert (user["source_id"], user["login_name"], user["location"]) == (
        source_id, "external", "here",
    )
    by_source = agent.op("gitea_admin_read", "AdminSearchUsers", source_id=source_id)
    assert [found["login"] for found in by_source] == [USER]


@pytest.mark.usefixtures("repo")
def test_a_pull_request_gets_its_reviewers(agent: AgentSimulator) -> None:
    agent.op(
        "gitea_write", "RepoCreateFile",
        **TARGET, filepath="change.txt", content="x", new_branch="change",
    )
    pull = agent.op(
        "gitea_write", "RepoCreatePullRequest",
        **TARGET, title="Change", head="change", base="main", reviewers=[USER],
    )

    read = agent.call("get_pull_request", **TARGET, index=pull["number"])
    assert [user["login"] for user in read["requested_reviewers"]] == [USER]
    listed = agent.op("gitea_read", "RepoListPullRequests", **TARGET, poster=ADMIN_USER)
    assert [item["number"] for item in listed] == [pull["number"]]
    assert agent.op("gitea_read", "RepoListPullRequests", **TARGET, poster=USER) == []


@pytest.mark.usefixtures("repo")
def test_editing_a_repository_leaves_the_other_settings(agent: AgentSimulator) -> None:
    agent.op(
        "gitea_write", "RepoEdit",
        **TARGET, has_wiki=False, allow_squash_merge=False, default_merge_style="rebase",
        has_issues=True, internal_tracker={"enable_issue_dependencies": True},
    )
    before = agent.call("get_repo", **TARGET)
    agent.op("gitea_write", "RepoEdit", **TARGET, description="new")
    after = agent.call("get_repo", **TARGET)

    assert (before["has_wiki"], before["allow_squash_merge"], before["private"]) == (
        False, False, True,
    )
    assert before["internal_tracker"] == {
        "enable_time_tracker": False,
        "allow_only_contributors_to_track_time": False,
        "enable_issue_dependencies": True,
    }
    changed = {key for key in before if before[key] != after[key]} - {"updated_at"}
    assert changed == {"description"}


@pytest.mark.usefixtures("repo")
def test_a_deadline_is_set_by_write_and_deleted_by_delete_only(agent: AgentSimulator) -> None:
    index = agent.call("create_issue", **TARGET, title="t", body="<brief>t</brief>")["number"]
    issue = TARGET | {"index": index}

    due = "2031-05-06T00:00:00Z"
    agent.op("gitea_write", "IssueEditIssueDeadline", **issue, due_date=due)
    assert agent.call("get_issue", **issue)["due_date"].startswith("2031-05-06")

    with pytest.raises(ToolError, match="due_date - Input should be"):
        agent.op("gitea_write", "IssueEditIssueDeadline", **issue, due_date=None)
    with pytest.raises(ToolError, match="belongs to 'gitea_delete'"):
        agent.op("gitea_write", "IssueDeleteIssueDeadline", **issue)
    assert agent.call("get_issue", **issue)["due_date"].startswith("2031-05-06")

    agent.op("gitea_delete", "IssueDeleteIssueDeadline", **issue)
    assert agent.call("get_issue", **issue)["due_date"] is None


@pytest.mark.usefixtures("repo")
def test_a_list_is_whole_or_one_page(agent: AgentSimulator) -> None:
    def logins(**params: Any) -> list[str]:
        return [u["login"] for u in agent.op("gitea_admin_read", "AdminSearchUsers", **params)]

    assert {ADMIN_USER, USER} <= set(logins(limit=1))
    assert len(logins(limit=1, page=1)) == 1


@pytest.mark.usefixtures("repo")
def test_issues_come_in_pages(agent: AgentSimulator) -> None:
    label = agent.call("create_repo_label", **TARGET, name="paged", color="#00ff00")
    created = [
        agent.call(
            "create_issue", **TARGET, title=f"p{i}", body="<brief>p</brief>", labels=[label["id"]]
        )["number"]
        for i in range(53)
    ]

    def numbers(**params: Any) -> list[int]:
        issues = agent.op("gitea_read", "IssueListIssues", **TARGET, labels="paged", **params)
        return [issue["number"] for issue in issues]

    newest_first = created[::-1]
    assert numbers() == newest_first[:20]
    assert numbers(page=3) == newest_first[40:]
    assert numbers(page=4) == []
    assert numbers(page=2, limit=10) == newest_first[10:20]
    # Gitea serves at most 50 items a page, whatever `limit` asks for.
    assert numbers(limit=100) == newest_first[:50]


@pytest.mark.usefixtures("repo")
def test_files_are_written_and_read_as_text(agent: AgentSimulator) -> None:
    path, text = "docs/a b#1.md", "caf\u00e9\n"
    created = agent.op(
        "gitea_write", "RepoCreateFile",
        **TARGET, filepath=path, content=text, message="add",
        author={"name": "Someone", "email": "someone@test.local"},
        dates={"author": "2020-01-02T03:04:05+03:00"},
    )
    assert created["commit"]["author"]["name"] == "Someone"
    assert created["commit"]["author"]["date"] == "2020-01-02T00:04:05Z"
    assert agent.text("gitea_read", "RepoGetRawFile", **TARGET, filepath=path) == text
    entry = agent.op("gitea_read", "RepoGetContents", **TARGET, filepath=path)
    assert base64.b64decode(entry["content"]).decode() == text

    agent.op(
        "gitea_write", "RepoChangeFiles",
        **TARGET, message="several",
        files=[
            {"operation": "update", "path": path, "content": "", "sha": entry["sha"]},
            {"operation": "create", "path": "docs/other.md", "content": "other"},
        ],
    )
    listed = agent.op("gitea_read", "RepoGetDirContents", **TARGET, filepath="docs")
    assert {item["path"]: item["size"] for item in listed} == {path: 0, "docs/other.md": 5}
    root = agent.op("gitea_read", "RepoGetContentsList", **TARGET)
    assert "docs" in [item["name"] for item in root]

    other = next(item for item in listed if item["size"])
    agent.op("gitea_delete", "RepoDeleteFile", **TARGET, filepath=other["path"], sha=other["sha"])
    listed = agent.op("gitea_read", "RepoGetDirContents", **TARGET, filepath="docs")
    assert [item["path"] for item in listed] == [path]
    with pytest.raises(ToolError, match="force_push - Extra inputs are not permitted"):
        agent.op(
            "gitea_write", "RepoCreateFile", **TARGET, filepath="f", content="", force_push=True
        )


@pytest.mark.usefixtures("repo")
def test_ci_is_awaited_by_the_pushed_commit_and_by_the_run(agent: AgentSimulator) -> None:
    pushed = agent.op(
        "gitea_write", "RepoCreateFile",
        **TARGET, filepath=".gitea/workflows/push.yml", content=WORKFLOW,
    )["commit"]["sha"]
    deadline = time.monotonic() + 20
    while not (runs := agent.op("gitea_read", "GetWorkflowRuns", **TARGET, head_sha=pushed)):
        assert time.monotonic() < deadline, "the push started no run"
        time.sleep(0.2)
    assert agent.op("gitea_read", "GetWorkflowRuns", **TARGET, page=2) == []
    # No runner is registered, so a cancelled run is the only one that ends.
    agent.call("cancel_workflow_run", **TARGET, run_id=runs[0]["id"])

    by_commit = agent.op("gitea_read", "WorkflowRunsWait", **TARGET, head_sha=pushed)
    by_run = agent.op("gitea_read", "WorkflowRunsWait", **TARGET, run_id=runs[0]["id"])

    assert by_commit["finished"] is True
    assert [(r["id"], r["conclusion"]) for r in by_commit["result"]] == [
        (runs[0]["id"], "cancelled")
    ]
    assert [job["name"] for job in by_commit["enrichment"]["jobs"]] == ["check"]
    assert by_run == by_commit
    with pytest.raises(ToolError, match="API 404 GET .*/git/commits/"):
        agent.op("gitea_read", "WorkflowRunsWait", **TARGET, head_sha="0" * 40)


@pytest.mark.usefixtures("repo")
def test_a_commit_without_ci_is_not_awaited(agent: AgentSimulator, monkeypatch) -> None:
    monkeypatch.setattr(waits, "_START_LIMIT", 6.0)
    pushed = agent.op(
        "gitea_write", "RepoCreateFile",
        **TARGET, filepath="no-ci.txt", content="x", new_branch="no-ci",
        message="No CI [skip ci]",
    )["commit"]["sha"]

    answer = agent.op("gitea_read", "WorkflowRunsWait", **TARGET, head_sha=pushed)

    assert (answer["finished"], answer["result"]) == (True, [])
    assert answer["hint"].startswith("No workflow has started on this commit")

