"""The filters of issues and their comments.

Gitea ignores unknown filters, so check both matching and non-matching rows.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from conftest import ADMIN_USER, AgentSimulator

pytestmark = pytest.mark.integration

PREFIX = "fsem-issues"
REPO = f"{PREFIX}-semantics"
ORG = f"{PREFIX}-org"
ORG_REPO = f"{PREFIX}-org-repo"
LABEL = f"{PREFIX}-label"
BRANCH = f"{PREFIX}/pr-source"

# MARKER is in every title this module creates, so one search returns them all
# and can serve as the unfiltered baseline; NEEDLE is in exactly one title.
# Neither appears in any body or comment, because Gitea's issue search also
# matches those and would otherwise widen a search behind our back.
MARKER = "fsemissuesmarker"
NEEDLE = "fsemissuesneedle"

OPEN_TITLE = f"{MARKER} {NEEDLE} open labeled issue"
CLOSED_TITLE = f"{MARKER} closed control issue"
PR_TITLE = f"{MARKER} pull request"
ORG_TITLE = f"{MARKER} org owned issue"

# Gitea stores comment timestamps with second granularity: two comments created
# inside the same second are indistinguishable to since/before.
COMMENT_GAP_SECONDS = 1.2

SEARCH_INDEX_TIMEOUT = 60.0
SEARCH_INDEX_INTERVAL = 0.5


@dataclass(frozen=True)
class World:
    """Identifiers of the objects the fixture created, for scoped assertions."""

    open_index: int
    closed_index: int
    pr_index: int
    early_comment_id: int
    early_updated_at: str
    late_comment_id: int
    late_updated_at: str


def _drop_leftovers(agent: AgentSimulator) -> None:
    """Delete what an aborted earlier run left behind, or creation would 409."""
    own_repos = {
        repo["full_name"] for repo in agent.op("gitea_read", "UserListRepos", username=ADMIN_USER)
    }
    if f"{ADMIN_USER}/{REPO}" in own_repos:
        agent.op("gitea_delete", "RepoDelete", owner=ADMIN_USER, repo=REPO)

    if ORG not in {org["username"] for org in agent.op("gitea_read", "OrgListCurrentUserOrgs")}:
        return
    org_repos = {repo["full_name"] for repo in agent.op("gitea_read", "OrgListRepos", org=ORG)}
    if f"{ORG}/{ORG_REPO}" in org_repos:
        agent.op("gitea_delete", "RepoDelete", owner=ORG, repo=ORG_REPO)
    agent.op("gitea_delete", "OrgDelete", org=ORG)


def _issue_numbers(agent: AgentSimulator, **params: Any) -> set[int]:
    return {
        issue["number"]
        for issue in agent.op(
            "gitea_read", "IssueListIssues", owner=ADMIN_USER, repo=REPO, limit=50, **params
        )["items"]
    }


def _search_titles(agent: AgentSimulator, **params: Any) -> set[str]:
    """Titles, because the search covers all repositories, and a number may come from another one."""
    found = agent.op("gitea_read", "IssueSearchIssues", limit=50, **params)["items"]
    return {issue["title"] for issue in found}


def _await_search_index(agent: AgentSimulator) -> None:
    """IssueSearchIssues uses an asynchronously updated index."""
    expected = {OPEN_TITLE, CLOSED_TITLE, PR_TITLE, ORG_TITLE}
    deadline = time.monotonic() + SEARCH_INDEX_TIMEOUT
    indexed: set[str] = set()
    while time.monotonic() < deadline:
        indexed = _search_titles(agent, q=MARKER, state="all")
        if expected <= indexed:
            return
        time.sleep(SEARCH_INDEX_INTERVAL)
    raise AssertionError(
        f"issue search index did not catch up within {SEARCH_INDEX_TIMEOUT}s; "
        f"still missing {sorted(expected - indexed)}"
    )


def _comment_ids(agent: AgentSimulator, **params: Any) -> set[int]:
    return {
        comment["id"]
        for comment in agent.op(
            "gitea_read", "IssueGetRepoComments", owner=ADMIN_USER, repo=REPO, **params
        )
    }


def _assert_two_sided(
    what: str,
    baseline: set[Any],
    filtered: set[Any],
    kept: Any,
    dropped: Any,
) -> None:
    """Assert the filter keeps `kept` and drops `dropped`, both present unfiltered."""
    assert kept in baseline, f"{what}: {kept!r} missing from the unfiltered baseline"
    assert dropped in baseline, (
        f"{what}: {dropped!r} missing from the unfiltered baseline"
    )
    assert kept in filtered, f"{what}: filter dropped the matching {kept!r}"
    assert dropped not in filtered, f"{what}: filter kept the non-matching {dropped!r}"


@pytest.fixture(scope="class")
def world(agent: AgentSimulator) -> Iterator[World]:
    _drop_leftovers(agent)
    agent.op(
        "gitea_write", "CreateCurrentUserRepo",
        name=REPO,
        description="Fixture repo for issue filter semantics",
        private=True,
        auto_init=True,
        default_branch="main",
    )
    label = agent.op(
        "gitea_write", "IssueCreateLabel", owner=ADMIN_USER, repo=REPO, name=LABEL, color="#00ff00"
    )

    open_issue = agent.op(
        "gitea_write", "IssueCreateIssue",
        owner=ADMIN_USER,
        repo=REPO,
        title=OPEN_TITLE,
        body="<brief>Open issue carrying the label</brief>\nMatches every filter.",
    )
    agent.op(
        "gitea_write", "IssueAddLabel",
        owner=ADMIN_USER,
        repo=REPO,
        index=open_issue["number"],
        labels=[label["id"]],
    )
    closed_issue = agent.op(
        "gitea_write", "IssueCreateIssue",
        owner=ADMIN_USER,
        repo=REPO,
        title=CLOSED_TITLE,
        body="<brief>Closed issue with no label</brief>\nThe control object.",
    )
    agent.op(
        "gitea_write", "IssueEditIssue",
        owner=ADMIN_USER,
        repo=REPO,
        index=closed_issue["number"],
        state="closed",
    )

    agent.op(
        "gitea_write", "RepoCreateBranch",
        owner=ADMIN_USER,
        repo=REPO,
        new_branch_name=BRANCH,
        old_ref_name="main",
    )
    agent.op(
        "gitea_write", "RepoCreateFile",
        owner=ADMIN_USER,
        repo=REPO,
        filepath="fsem-issues.txt",
        content="filter semantics fixture\n",
        message="Add a file so the fixture PR has a diff",
        branch=BRANCH,
    )
    pull = agent.op(
        "gitea_write", "RepoCreatePullRequest",
        owner=ADMIN_USER,
        repo=REPO,
        title=PR_TITLE,
        head=BRANCH,
        base="main",
        body="<brief>Fixture PR for the issues/pulls type filter</brief>",
    )

    early = agent.op(
        "gitea_write", "IssueCreateComment",
        owner=ADMIN_USER,
        repo=REPO,
        index=open_issue["number"],
        body="Earlier fixture comment.",
    )
    time.sleep(COMMENT_GAP_SECONDS)
    late = agent.op(
        "gitea_write", "IssueCreateComment",
        owner=ADMIN_USER,
        repo=REPO,
        index=closed_issue["number"],
        body="Later fixture comment.",
    )
    # Timestamps read back from Gitea, not guessed; equal ones would make the
    # since/before tests vacuous.
    assert early["updated_at"] != late["updated_at"], (
        "fixture comments share an update timestamp "
        f"({early['updated_at']!r}); since/before cannot separate them"
    )

    agent.op(
        "gitea_write", "OrgCreate",
        username=ORG,
        description="Fixture org for the search owner filter",
        visibility="private",
    )
    agent.op(
        "gitea_write", "CreateOrgRepo",
        org=ORG,
        name=ORG_REPO,
        description="Fixture org repo for the search owner filter",
        private=True,
        auto_init=True,
        default_branch="main",
    )
    agent.op(
        "gitea_write", "IssueCreateIssue",
        owner=ORG,
        repo=ORG_REPO,
        title=ORG_TITLE,
        body="<brief>Issue owned by the fixture org</brief>\nOff-owner control.",
    )
    _await_search_index(agent)

    yield World(
        open_index=open_issue["number"],
        closed_index=closed_issue["number"],
        pr_index=pull["number"],
        early_comment_id=early["id"],
        early_updated_at=early["updated_at"],
        late_comment_id=late["id"],
        late_updated_at=late["updated_at"],
    )

    agent.op("gitea_delete", "RepoDelete", owner=ADMIN_USER, repo=REPO)
    agent.op("gitea_delete", "RepoDelete", owner=ORG, repo=ORG_REPO)
    agent.op("gitea_delete", "OrgDelete", org=ORG)


@pytest.mark.usefixtures("world")
class TestIssueFilterSemantics:
    def test_list_issues_state(self, agent: AgentSimulator, world: World) -> None:
        """state=open keeps the open issue and drops the closed one, and back."""
        baseline = _issue_numbers(agent, state="all")
        _assert_two_sided(
            "IssueListIssues state=open",
            baseline,
            _issue_numbers(agent, state="open"),
            world.open_index,
            world.closed_index,
        )
        _assert_two_sided(
            "IssueListIssues state=closed",
            baseline,
            _issue_numbers(agent, state="closed"),
            world.closed_index,
            world.open_index,
        )

    def test_list_issues_labels(self, agent: AgentSimulator, world: World) -> None:
        """labels takes label NAMES: the unlabeled issue must drop out."""
        _assert_two_sided(
            f"IssueListIssues labels={LABEL}",
            _issue_numbers(agent, state="all"),
            _issue_numbers(agent, state="all", labels=LABEL),
            world.open_index,
            world.closed_index,
        )

    def test_list_issues_type(self, agent: AgentSimulator, world: World) -> None:
        """type splits issues from PRs; unfiltered the endpoint returns both."""
        baseline = _issue_numbers(agent, state="all")
        _assert_two_sided(
            "IssueListIssues type=issues",
            baseline,
            _issue_numbers(agent, state="all", type="issues"),
            world.open_index,
            world.pr_index,
        )
        _assert_two_sided(
            "IssueListIssues type=pulls",
            baseline,
            _issue_numbers(agent, state="all", type="pulls"),
            world.pr_index,
            world.open_index,
        )

    def test_search_issues_query(self, agent: AgentSimulator) -> None:
        _assert_two_sided(
            f"IssueSearchIssues q={NEEDLE}",
            _search_titles(agent, q=MARKER, state="all"),
            _search_titles(agent, q=NEEDLE, state="all"),
            OPEN_TITLE,
            CLOSED_TITLE,
        )

        (found,) = agent.op("gitea_read", "IssueSearchIssues", q=NEEDLE, state="all")["items"]
        assert (found["repo"], found["title"]) == (f"{ADMIN_USER}/{REPO}", OPEN_TITLE)

    def test_search_issues_owner(self, agent: AgentSimulator) -> None:
        baseline = _search_titles(agent, q=MARKER, state="all")
        _assert_two_sided(
            f"IssueSearchIssues owner={ADMIN_USER}",
            baseline,
            _search_titles(agent, q=MARKER, state="all", owner=ADMIN_USER),
            OPEN_TITLE,
            ORG_TITLE,
        )
        _assert_two_sided(
            f"IssueSearchIssues owner={ORG}",
            baseline,
            _search_titles(agent, q=MARKER, state="all", owner=ORG),
            ORG_TITLE,
            OPEN_TITLE,
        )

    def test_search_issues_state(self, agent: AgentSimulator) -> None:
        """state=open keeps the open issue and drops the closed one, and back."""
        baseline = _search_titles(agent, q=MARKER, state="all")
        _assert_two_sided(
            "IssueSearchIssues state=open",
            baseline,
            _search_titles(agent, q=MARKER, state="open"),
            OPEN_TITLE,
            CLOSED_TITLE,
        )
        _assert_two_sided(
            "IssueSearchIssues state=closed",
            baseline,
            _search_titles(agent, q=MARKER, state="closed"),
            CLOSED_TITLE,
            OPEN_TITLE,
        )

    def test_search_issues_labels(self, agent: AgentSimulator) -> None:
        """labels takes label NAMES here too: the unlabeled issue must drop out."""
        _assert_two_sided(
            f"IssueSearchIssues labels={LABEL}",
            _search_titles(agent, q=MARKER, state="all"),
            _search_titles(agent, q=MARKER, state="all", labels=LABEL),
            OPEN_TITLE,
            CLOSED_TITLE,
        )

    def test_search_issues_type(self, agent: AgentSimulator) -> None:
        """type splits issues from PRs; unfiltered the search returns both."""
        baseline = _search_titles(agent, q=MARKER, state="all")
        _assert_two_sided(
            "IssueSearchIssues type=issues",
            baseline,
            _search_titles(agent, q=MARKER, state="all", type="issues"),
            OPEN_TITLE,
            PR_TITLE,
        )
        _assert_two_sided(
            "IssueSearchIssues type=pulls",
            baseline,
            _search_titles(agent, q=MARKER, state="all", type="pulls"),
            PR_TITLE,
            OPEN_TITLE,
        )

    def test_repo_issue_comments_since(
        self, agent: AgentSimulator, world: World
    ) -> None:
        """since is inclusive at its own timestamp: the earlier comment drops out."""
        _assert_two_sided(
            "IssueGetRepoComments since",
            _comment_ids(agent),
            _comment_ids(agent, since=world.late_updated_at),
            world.late_comment_id,
            world.early_comment_id,
        )

    def test_repo_issue_comments_before(
        self, agent: AgentSimulator, world: World
    ) -> None:
        """before is inclusive at its own timestamp: the later comment drops out."""
        _assert_two_sided(
            "IssueGetRepoComments before",
            _comment_ids(agent),
            _comment_ids(agent, before=world.early_updated_at),
            world.early_comment_id,
            world.late_comment_id,
        )
