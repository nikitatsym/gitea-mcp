"""Issues on a real Gitea: an edit changes what the call names and nothing else, dependencies across repositories."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import ExitStack
from typing import Any

import pytest
from conftest import ADMIN_USER, TEST_GITEA, AgentSimulator, agent_session
from mcp_plinth import ToolError

from gitea_mcp import GiteaClient, Settings

pytestmark = pytest.mark.integration

READ, WRITE, ADMIN, DELETE = "gitea_read", "gitea_write", "gitea_admin_write", "gitea_delete"
NAME = f"issues-{time.time_ns()}"
REPO, OTHER = {"owner": ADMIN_USER, "repo": NAME}, {"owner": ADMIN_USER, "repo": f"{NAME}-other"}
BODY = "<brief>b</brief>"
PARTLY = "Gitea may have applied a part of this change before the error"


@pytest.fixture(scope="module", autouse=True)
def world(agent: AgentSimulator) -> Iterator[None]:
    with ExitStack() as cleanup:
        for repo in (REPO, OTHER):
            agent.op(WRITE, "CreateCurrentUserRepo", name=repo["repo"], private=False, auto_init=True)
            cleanup.callback(agent.op, DELETE, "RepoDelete", **repo)
        yield


@pytest.fixture(scope="module")
def full(agent: AgentSimulator) -> dict[str, Any]:
    """What an issue with every field is made of."""
    milestones = [agent.op(WRITE, "IssueCreateMilestone", **REPO, title=title)["id"] for title in ("m1", "m2")]
    projects = [agent.op(WRITE, "RepoCreateProject", **REPO, title=title)["id"] for title in ("p1", "p2")]
    label = agent.op(WRITE, "IssueCreateLabel", **REPO, name="bug", color="#ff0000")["id"]
    return {"milestones": milestones, "projects": projects, "label": label}


def _state(agent: AgentSimulator, issue: dict[str, Any]) -> dict[str, Any]:
    found = agent.op(READ, "IssueGetIssue", **issue)
    return {
        "title": found["title"],
        "body": found["body"],
        "state": found["state"],
        "ref": found["ref"],
        "due_date": found["due_date"] and found["due_date"][:10],
        "assignees": [user["login"] for user in found["assignees"] or []],
        "labels": [label["name"] for label in found["labels"]],
        "milestone": found["milestone"] and found["milestone"]["id"],
        "projects": sorted(project["id"] for project in found["projects"] or []),
    }


def test_a_new_issue_is_due_at_the_given_time_an_edited_one_at_the_end_of_the_day(agent: AgentSimulator) -> None:
    due = "2031-05-06T23:00:00-03:00"
    issue = REPO | {"index": agent.op(WRITE, "IssueCreateIssue", **REPO, title="due", body=BODY, due_date=due)["number"]}
    assert agent.op(READ, "IssueGetIssue", **issue)["due_date"] == "2031-05-07T02:00:00Z"

    agent.op(WRITE, "IssueEditIssue", **issue, due_date=due)
    assert agent.op(READ, "IssueGetIssue", **issue)["due_date"] == "2031-05-07T02:59:59Z"


def test_an_edit_keeps_what_it_does_not_name(agent: AgentSimulator, full: dict[str, Any]) -> None:
    (first, second), (one, two) = full["milestones"], full["projects"]
    made = agent.op(
        WRITE, "IssueCreateIssue", **REPO,
        title="t", body=BODY, ref="refs/heads/main", due_date="2030-01-31T10:00:00Z", assignees=[ADMIN_USER],
        labels=["bug"], milestone=first, projects=[one], closed=True,
    )
    issue = REPO | {"index": made["number"]}
    state = {
        "title": "t", "body": BODY, "state": "closed", "ref": "refs/heads/main", "due_date": "2030-01-31",
        "assignees": [ADMIN_USER], "labels": ["bug"], "milestone": first, "projects": [one],
    }
    assert _state(agent, issue) == state

    read_at = agent.op(READ, "IssueGetIssue", **issue)["content_version"]
    for given, changed in [
        ({"title": "new"}, {"title": "new"}),
        ({"body": f"{BODY} new", "content_version": read_at}, {"body": f"{BODY} new"}),
        ({"state": "open"}, {"state": "open"}),
        ({"ref": "refs/heads/next"}, {"ref": "refs/heads/next"}),
        ({"due_date": "2031-02-28T00:00:00Z"}, {"due_date": "2031-02-28"}),
        ({"milestone": second}, {"milestone": second}),
        ({"projects": [two]}, {"projects": [two]}),
        ({"unset_due_date": True}, {"due_date": None}),
        ({"assignees": []}, {"assignees": []}),
        ({"milestone": 0}, {"milestone": None}),
        ({"projects": []}, {"projects": []}),
        ({"ref": ""}, {"ref": ""}),
        ({}, {}),
    ]:
        agent.op(WRITE, "IssueEditIssue", **issue, **given)
        state |= changed
        assert _state(agent, issue) == state, given

    # A refused edit has changed nothing, the good title beside the bad input neither.
    for given, why in [
        ({"milestone": 99999}, "has no milestone 99999, and nothing was changed"),
        ({"body": f"{BODY} stale", "content_version": read_at}, "^API 409 "),
        ({"body": "no summary"}, "must contain a <brief>"),
        ({"assignee": ADMIN_USER}, "assignee - Gitea deprecates it: use assignees"),
        ({"state": "close"}, "state - Input should be"),
        ({"unset_due_date": False}, "unset_due_date - must not be false"),
    ]:
        with pytest.raises(ToolError, match=why) as refusal:
            agent.op(WRITE, "IssueEditIssue", **issue, title="other", **given)
        assert _state(agent, issue) == state, given
        assert (PARTLY in str(refusal.value)) == ("API" in why), given


@pytest.mark.parametrize(
    ("given", "status", "applied"),
    [
        ({"projects": [99999]}, 400, {"title": "new", "state": "closed"}),
        ({"assignees": [f"{NAME}-nobody"]}, 500, {"title": "new"}),
    ],
)
def test_an_edit_that_gitea_breaks_off_says_that_a_part_may_be_done(agent: AgentSimulator, given, status, applied) -> None:
    issue = REPO | {"index": agent.op(WRITE, "IssueCreateIssue", **REPO, title="old", body=BODY)["number"]}
    before = _state(agent, issue)

    with pytest.raises(ToolError, match=f"^API {status} PATCH ") as refusal:
        agent.op(WRITE, "IssueEditIssue", **issue, title="new", state="closed", **given)

    assert PARTLY in str(refusal.value)
    assert "Read the issue again with IssueGetIssue" in str(refusal.value)
    assert _state(agent, issue) == before | applied


def test_an_edit_of_a_pull_request_that_gitea_breaks_off_says_so_too(agent: AgentSimulator) -> None:
    agent.op(WRITE, "RepoCreateFile", **REPO, filepath="new", content="x", new_branch="work")
    made = agent.op(WRITE, "RepoCreatePullRequest", **REPO, title="old", head="work", base="main", body=BODY)
    pull = REPO | {"index": made["number"]}

    with pytest.raises(ToolError, match="^API 404 PATCH ") as refusal:
        agent.op(WRITE, "RepoEditPullRequest", **pull, title="new", state="closed", base="missing")

    found = agent.op(READ, "RepoGetPullRequest", **pull)
    assert (found["title"], found["state"], found["base"]["ref"]) == ("new", "closed", "main")
    assert PARTLY in str(refusal.value)
    assert "Read the pull request again with RepoGetPullRequest" in str(refusal.value)


def test_what_a_stranger_may_not_set_is_left_out(agent: AgentSimulator, full: dict[str, Any]) -> None:
    """As the descriptions say: Gitea answers with success."""
    name, password = f"{NAME}-user", "Issues-12345"
    agent.op(ADMIN, "AdminCreateUser", username=name, email=f"{name}@x.test", password=password, must_change_password=False)
    try:
        token = agent.op(ADMIN, "UserCreateToken", username=name, password=password, name="t", scopes=["all"])["sha1"]
        with agent_session(GiteaClient(settings=Settings(gitea_url=TEST_GITEA["GITEA_URL"], gitea_token=token))) as stranger:
            chosen = {"milestone": full["milestones"][0], "due_date": "2030-01-31T10:00:00Z", "assignees": [ADMIN_USER]}
            made = stranger.op(WRITE, "IssueCreateIssue", **REPO, title="s", body=BODY, labels=["bug"], **chosen)
            issue = REPO | {"index": made["number"]}
            stranger.op(WRITE, "IssueEditIssue", **issue, title="s2", projects=full["projects"], **chosen)
        found = _state(agent, issue)
    finally:
        agent.op(ADMIN, "AdminDeleteUser", username=name, purge=True)

    nothing = {"due_date": None, "assignees": [], "labels": [], "milestone": None, "projects": []}
    assert found == nothing | {"title": "s2", "body": BODY, "state": "open", "ref": ""}


@pytest.mark.parametrize("where", [{}, {"body_repo": OTHER["repo"]}, {"body_owner": ADMIN_USER, "body_repo": OTHER["repo"]}])
@pytest.mark.parametrize(
    ("make", "remove", "forward", "back"),
    [
        ("IssueCreateIssueDependencies", "IssueRemoveIssueDependencies", "IssueListIssueDependencies", "IssueListBlocks"),
        ("IssueCreateIssueBlocking", "IssueRemoveIssueBlocking", "IssueListBlocks", "IssueListIssueDependencies"),
    ],
)
def test_the_other_issue_is_in_the_same_repository_unless_another_is_named(agent, where, make, remove, forward, back) -> None:
    far = OTHER if where else REPO
    # Numbers that differ in the two repositories: a mixed up one finds another issue or none.
    here = [agent.op(WRITE, "IssueCreateIssue", **REPO, title="here", body=BODY)["number"] for _ in range(2)][-1]
    there = agent.op(WRITE, "IssueCreateIssue", **far, title="there", body=BODY)["number"]
    assert here != there
    near, distant = REPO | {"index": here}, far | {"index": there}

    def listed(operation: str, issue: dict[str, Any]) -> list[tuple[str, int]]:
        rows = agent.op(READ, operation, **issue, brief=False) if operation == "IssueListBlocks" else agent.op(READ, operation, **issue)
        return [(row["repository"]["name"], row["number"]) for row in rows]

    agent.op(WRITE, make, **near, body_index=there, **where)
    assert (listed(forward, near), listed(back, distant)) == ([(far["repo"], there)], [(REPO["repo"], here)])
    blocked = near if make.endswith("Dependencies") else distant
    with pytest.raises(ToolError, match="^API 412 "):
        agent.op(WRITE, "IssueEditIssue", **blocked, state="closed")

    agent.op(DELETE, remove, **near, body_index=there, **where)
    assert (listed(forward, near), listed(back, distant)) == ([], [])
    agent.op(WRITE, "IssueEditIssue", **blocked, state="closed")
