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
from conftest import ADMIN_PASS, ADMIN_USER, TESTS_DIR, AgentSimulator, agent_session
from mcp.server.mcpserver.exceptions import ToolError
from spec import CODEGEN

from gitea_mcp import GiteaClient, Settings, config, waits

pytestmark = pytest.mark.integration

REPO = "behaviour-repo"
USER = "behaviour-user"
TARGET = {"owner": ADMIN_USER, "repo": REPO}
BRIEF = "<brief>b</brief>"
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
        agent.op("gitea_delete", "RepoDelete", **TARGET)
    with ExitStack() as cleanup:
        agent.op("gitea_write", "CreateCurrentUserRepo", name=REPO, private=True, auto_init=True, default_branch="main")
        cleanup.callback(agent.op, "gitea_delete", "RepoDelete", **TARGET)
        agent.op(
            "gitea_admin_write", "AdminCreateUser",
            username=USER, email=f"{USER}@test.local", password="Behaviour12345",
            full_name="Full Name", restricted=True, must_change_password=False,
        )
        cleanup.callback(
            agent.op, "gitea_admin_write", "AdminDeleteUser", username=USER, purge=True
        )
        agent.op("gitea_admin_write", "RepoAddCollaborator", **TARGET, collaborator=USER, permission="write")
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


def test_a_user_is_confined_to_the_granted_repositories(
    agent: AgentSimulator, gitea_instance: str, source_id: int
) -> None:
    """The task that the generated operations were made for: every step of the admin goes through MCP."""
    name = f"confined-{time.time_ns()}"
    granted = {"owner": ADMIN_USER, "repo": f"{name}-granted"}
    # Any user sees it, a visitor without an account does not: only the restriction hides it.
    other = {"owner": f"{name}-org", "repo": f"{name}-other"}
    login = {"source_id": source_id, "login_name": "external"}

    def binding() -> dict[str, Any]:
        user = _find_user(agent, name)
        return {field: user[field] for field in login}

    with ExitStack() as cleanup:
        agent.op("gitea_write", "CreateCurrentUserRepo", name=granted["repo"], private=True, auto_init=True)
        cleanup.callback(agent.op, "gitea_delete", "RepoDelete", **granted)
        agent.op("gitea_write", "OrgCreate", username=other["owner"], visibility="limited")
        cleanup.callback(agent.op, "gitea_delete", "OrgDelete", org=other["owner"])
        agent.op("gitea_write", "CreateOrgRepo", org=other["owner"], name=other["repo"], private=False)
        cleanup.callback(agent.op, "gitea_delete", "RepoDelete", **other)
        agent.op(
            "gitea_admin_write", "AdminCreateUser",
            username=name, email=f"{name}@test.local", must_change_password=False, **login,
        )
        cleanup.callback(agent.op, "gitea_admin_write", "AdminDeleteUser", username=name, purge=True)
        # The user logs in elsewhere and has no password here, so the admin makes the token.
        created = httpx2.post(
            f"{gitea_instance}/api/v1/users/{name}/tokens",
            json={"name": name, "scopes": ["all"]}, auth=(ADMIN_USER, ADMIN_PASS),
        )
        token = created.raise_for_status().json()["sha1"]
        with agent_session(GiteaClient(settings=Settings(gitea_url=gitea_instance, gitea_token=token))) as user:

            def seen() -> list[str]:
                return [repo["full_name"] for repo in user.op("gitea_read", "RepoSearch", q=name)]

            assert seen() == ["/".join(other.values())]
            user.op("gitea_write", "CreateCurrentUserRepo", name="before", private=True)
            user.op("gitea_delete", "RepoDelete", owner=name, repo="before")

            agent.op(
                "gitea_admin_write", "AdminEditUser",
                username=name, restricted=True, max_repo_creation=0, allow_create_organization=False,
            )
            agent.op("gitea_admin_write", "RepoAddCollaborator", **granted, collaborator=name, permission="write")

            assert seen() == ["/".join(granted.values())]
            assert user.op("gitea_read", "RepoGet", **granted)["name"] == granted["repo"]
            with pytest.raises(ToolError, match="^API 404 GET "):
                user.op("gitea_read", "RepoGet", **other)
            with pytest.raises(ToolError, match="^API 403 POST /user/repos"):
                user.op("gitea_write", "CreateCurrentUserRepo", name="after", private=True)
            with pytest.raises(ToolError, match="^API 403 POST /orgs"):
                user.op("gitea_write", "OrgCreate", username=f"{name}-own", visibility="private")
            assert agent.op("gitea_read", "UserListRepos", username=name) == []
            assert binding() == login

            # As the description of max_repo_creation says: only a setting of the server stops this.
            user.op("gitea_write", "CreateFork", **granted)
            assert [repo["fork"] for repo in agent.op("gitea_read", "UserListRepos", username=name)] == [True]


@pytest.mark.usefixtures("repo")
def test_a_fork_is_as_public_as_its_source(agent: AgentSimulator, monkeypatch) -> None:
    """Gitea gives no choice, so a server without --allow-public refuses before the request."""
    monkeypatch.setattr(config, "_allow_public", False)
    org = f"fork-{time.time_ns()}"
    where = {"owner": ADMIN_USER, "repo": org}

    def forks(source: dict[str, str]) -> list[bool]:
        return [fork["private"] for fork in agent.op("gitea_read", "ListForks", **source)]

    with ExitStack() as cleanup:
        agent.op("gitea_write", "OrgCreate", username=org, visibility="private")
        cleanup.callback(agent.op, "gitea_delete", "OrgDelete", org=org)
        with monkeypatch.context() as public:
            public.setattr(config, "_allow_public", True)
            agent.op("gitea_write", "CreateCurrentUserRepo", name=org, private=False, auto_init=True)
            cleanup.callback(agent.op, "gitea_delete", "RepoDelete", **where)
            agent.op("gitea_write", "CreateOrgRepo", org=org, name="inside", private=False, auto_init=True)
            cleanup.callback(agent.op, "gitea_delete", "RepoDelete", owner=org, repo="inside")

        with pytest.raises(ToolError, match=f"^{ADMIN_USER}/{org} is public, its fork would be too"):
            agent.op("gitea_write", "CreateFork", **where, organization=org)
        assert forks(where) == []

        inside = {"owner": org, "repo": "inside"}
        agent.op("gitea_write", "CreateFork", **inside, name=f"{org}-inside")
        cleanup.callback(agent.op, "gitea_delete", "RepoDelete", owner=ADMIN_USER, repo=f"{org}-inside")
        assert forks(inside) == [True]


@pytest.mark.usefixtures("repo")
def test_a_pull_request_gets_its_reviewers(agent: AgentSimulator) -> None:
    agent.op(
        "gitea_write", "RepoCreateFile",
        **TARGET, filepath="change.txt", content="x", new_branch="change",
    )
    pull = agent.op(
        "gitea_write", "RepoCreatePullRequest",
        **TARGET, title="Change", head="change", base="main", body=BRIEF, reviewers=[USER],
    )

    read = agent.op("gitea_read", "RepoGetPullRequest", **TARGET, index=pull["number"])
    assert [user["login"] for user in read["requested_reviewers"]] == [USER]
    listed = agent.op("gitea_read", "RepoListPullRequests", **TARGET, poster=ADMIN_USER)
    assert [item["number"] for item in listed] == [pull["number"]]
    assert agent.op("gitea_read", "RepoListPullRequests", **TARGET, poster=USER) == []


@pytest.mark.usefixtures("repo")
def test_editing_a_repository_leaves_the_other_settings(agent: AgentSimulator) -> None:
    tracker = {
        "enable_time_tracker": False,
        "allow_only_contributors_to_track_time": False,
        "enable_issue_dependencies": True,
    }
    agent.op(
        "gitea_write", "RepoEdit",
        **TARGET, has_wiki=False, allow_squash_merge=False, default_merge_style="rebase",
        has_issues=True, internal_tracker=tracker,
    )
    before = agent.op("gitea_read", "RepoGet", **TARGET)
    agent.op("gitea_write", "RepoEdit", **TARGET, description="new")
    after = agent.op("gitea_read", "RepoGet", **TARGET)

    assert (before["has_wiki"], before["allow_squash_merge"], before["private"]) == (
        False, False, True,
    )
    assert before["internal_tracker"] == tracker
    changed = {key for key in before if before[key] != after[key]} - {"updated_at"}
    assert changed == {"description"}


@pytest.mark.usefixtures("repo")
def test_a_deadline_is_set_by_write_and_deleted_by_delete_only(agent: AgentSimulator) -> None:
    index = agent.op("gitea_write", "CreateIssue", **TARGET, title="t", body="<brief>t</brief>")["number"]
    issue = TARGET | {"index": index}

    due = "2031-05-06T00:00:00Z"
    agent.op("gitea_write", "IssueEditIssueDeadline", **issue, due_date=due)
    assert agent.op("gitea_read", "IssueGetIssue", **issue)["due_date"].startswith("2031-05-06")

    with pytest.raises(ToolError, match="due_date - Input should be"):
        agent.op("gitea_write", "IssueEditIssueDeadline", **issue, due_date=None)
    with pytest.raises(ToolError, match="belongs to 'gitea_delete'"):
        agent.op("gitea_write", "IssueDeleteIssueDeadline", **issue)
    assert agent.op("gitea_read", "IssueGetIssue", **issue)["due_date"].startswith("2031-05-06")

    agent.op("gitea_delete", "IssueDeleteIssueDeadline", **issue)
    assert agent.op("gitea_read", "IssueGetIssue", **issue)["due_date"] is None


@pytest.mark.usefixtures("repo")
def test_a_list_is_whole_or_one_page(agent: AgentSimulator) -> None:
    whole = agent.op("gitea_admin_read", "AdminSearchUsers", limit=1)
    page = agent.op("gitea_admin_read", "AdminSearchUsers", limit=1, page=1)

    assert {ADMIN_USER, USER} <= {user["login"] for user in whole}
    assert len(page["items"]) == 1
    assert page["next"] == {"limit": 1, "page": 2}


@pytest.mark.usefixtures("repo")
def test_issues_come_in_pages(agent: AgentSimulator) -> None:
    label = agent.op("gitea_write", "IssueCreateLabel", **TARGET, name="paged", color="#00ff00")
    created = [
        agent.op(
            "gitea_write", "CreateIssue", **TARGET, title=f"p{i}", body="<brief>p</brief>", labels=[label["id"]]
        )["number"]
        for i in range(53)
    ]

    def numbers(**params: Any) -> tuple[list[int], Any]:
        answer = agent.op("gitea_read", "IssueListIssues", **TARGET, labels="paged", **params)
        return [issue["number"] for issue in answer["items"]], answer.get("next")

    newest_first = created[::-1]
    following = TARGET | {"labels": "paged", "brief": True, "limit": 20}
    assert numbers() == (newest_first[:20], following | {"page": 2})
    assert numbers(page=2) == (newest_first[20:40], following | {"page": 3})
    assert numbers(page=3) == (newest_first[40:], None)
    assert numbers(page=4) == ([], None)
    # Gitea serves at most 50 items a page, whatever `limit` asks for.
    assert numbers(limit=100) == (newest_first[:50], following | {"page": 2, "limit": 100})
    assert numbers(limit=100, page=2) == (newest_first[50:], None)


@pytest.mark.usefixtures("repo")
@pytest.mark.parametrize("limit", [1, 50])
def test_a_timeline_is_read_past_a_page_that_gitea_empties(agent: AgentSimulator, limit: int) -> None:
    """Gitea drops the code comments of a review from the timeline after it has cut the page."""
    branch = f"timeline-{limit}"
    agent.op(
        "gitea_write", "RepoCreateFile",
        **TARGET, filepath=f"{branch}.txt", content="x", new_branch=branch,
    )
    pull = agent.op(
        "gitea_write", "RepoCreatePullRequest", **TARGET, title=branch, head=branch, base="main", body=BRIEF
    )
    issue = TARGET | {"index": pull["number"]}
    comments = [{"path": f"{branch}.txt", "body": f"c{i}", "new_position": 1} for i in range(120)]
    agent.op("gitea_write", "RepoCreatePullReview", **issue, event="COMMENT", comments=comments)
    after = [
        agent.op("gitea_write", "IssueCreateComment", **issue, body=f"after {i}")["id"]
        for i in range(60)
    ]

    timeline = agent.op("gitea_read", "IssueGetCommentsAndTimeline", **issue, limit=limit)

    assert [event["id"] for event in timeline if event["body"].startswith("after")] == after
    emptied = agent.op("gitea_read", "IssueGetCommentsAndTimeline", **issue, page=2, limit=50)
    assert emptied == {"items": [], "next": issue | {"page": 3, "limit": 50}}


@pytest.mark.usefixtures("repo")
def test_a_list_of_wiki_pages_is_whole(agent: AgentSimulator) -> None:
    agent.op("gitea_write", "RepoEdit", **TARGET, has_wiki=True)
    titles = {"Page-0", "Page-1", "Page-2"}
    for title in titles:
        agent.op("gitea_write", "RepoCreateWikiPage", **TARGET, title=title, content="x")

    for limit in (1, 2, 50):
        listed = agent.op("gitea_read", "RepoGetWikiPages", **TARGET, limit=limit)
        assert {page["title"] for page in listed} == titles
    # What the description says of limit = 1: Gitea takes it for its default.
    page = agent.op("gitea_read", "RepoGetWikiPages", **TARGET, limit=1, page=1)
    assert {page["title"] for page in page["items"]} == titles
    assert "next" not in page


@pytest.mark.usefixtures("repo")
def test_a_write_to_a_renamed_repository_is_an_error(agent: AgentSimulator) -> None:
    old, new = ({"owner": ADMIN_USER, "repo": name} for name in ("behaviour-old", "behaviour-new"))
    agent.op("gitea_write", "CreateCurrentUserRepo", name=old["repo"], private=True)
    agent.op("gitea_write", "RepoEdit", **old, name=new["repo"])
    try:
        with pytest.raises(ToolError, match=r"API 301 PATCH .*redirects to .*/behaviour-new\b"):
            agent.op("gitea_write", "RepoEdit", **old, description="lost")
        assert agent.op("gitea_read", "RepoGet", **new)["description"] == ""
    finally:
        agent.op("gitea_delete", "RepoDelete", **new)


@pytest.mark.usefixtures("repo")
def test_an_outsider_is_told_of_public_members_only(agent: AgentSimulator, gitea_instance: str) -> None:
    """Gitea answers an outsider with a redirect to the check of public membership."""
    org = f"behaviour-org-{time.time_ns()}"
    agent.op("gitea_write", "OrgCreate", username=org, visibility="public")
    created = httpx2.post(
        f"{gitea_instance}/api/v1/users/{USER}/tokens",
        json={"name": org, "scopes": ["all"]}, auth=(USER, "Behaviour12345"),
    )
    member = {"org": org, "username": ADMIN_USER}
    settings = Settings(gitea_url=gitea_instance, gitea_token=created.raise_for_status().json()["sha1"])
    try:
        with agent_session(GiteaClient(settings=settings)) as outsider:
            with pytest.raises(ToolError, match="API 404"):
                outsider.op("gitea_read", "OrgIsMember", **member)
            agent.op("gitea_write", "OrgPublicizeMember", **member)
            assert outsider.op("gitea_read", "OrgIsMember", **member) == {"status": "ok"}
    finally:
        agent.op("gitea_delete", "OrgDelete", org=org)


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
    with pytest.raises(ToolError, match="force_push - RepoForcePushFiles in gitea_execute"):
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
    while not (runs := agent.op("gitea_read", "GetWorkflowRuns", **TARGET, head_sha=pushed)["items"]):
        assert time.monotonic() < deadline, "the push started no run"
        time.sleep(0.2)
    assert agent.op("gitea_read", "GetWorkflowRuns", **TARGET, page=2) == {"items": []}
    # No runner is registered, so a cancelled run is the only one that ends.
    agent.op("gitea_execute", "CancelWorkflowRun", **TARGET, run=runs[0]["id"])

    # The short list of commits leads to the wait, and the lists of the whole server to the repository.
    (newest,) = agent.op("gitea_read", "RepoGetAllCommits", **TARGET, limit=1, files=True, verification=True)["items"]
    assert newest["files"] == [{"filename": ".gitea/workflows/push.yml", "status": "added"}]
    assert newest["verification"]["verified"] is False
    assert (newest["sha"], runs[0]["head_sha"]) == (pushed, pushed)
    for group, operation in (("gitea_admin_read", "ListAdminWorkflowRuns"), ("gitea_read", "GetUserWorkflowRuns")):
        rows = agent.op(group, operation, head_sha=pushed)["items"]
        assert [(row["repo"], row["id"]) for row in rows] == [(f"{ADMIN_USER}/{REPO}", runs[0]["id"])]
    for group, operation in (("gitea_admin_read", "ListAdminWorkflowJobs"), ("gitea_read", "GetUserWorkflowJobs")):
        urls = [job["run_url"] for job in agent.op(group, operation)["items"]]
        assert any(url.endswith(f"/repos/{ADMIN_USER}/{REPO}/actions/runs/{runs[0]['id']}") for url in urls)

    by_commit = agent.op("gitea_read", "WorkflowRunsWait", **TARGET, head_sha=newest["sha"])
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

