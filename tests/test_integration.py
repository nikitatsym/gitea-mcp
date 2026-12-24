"""Integration tests — an agent works with Gitea entirely through MCP tools.

The test simulates a realistic agent workflow:
1. Check connection → 2. Create repo → 3. Work with files →
4. Create branches → 5. Work with issues (full lifecycle) →
6. Create and merge PR → 7. Tags and releases →
8. Wiki → 9. Actions/CI → 10. Org and teams →
11. Admin operations → 12. Cleanup
"""

import base64
import time
from contextlib import ExitStack, contextmanager

import pytest
from conftest import (
    plant_bare_repo,
    upload_generic_package,
    wait_for_pr_mergeable,
    wait_for_workflow_run,
)
from mcp_plinth import ToolError

pytestmark = pytest.mark.integration

ADMIN_USER = "testadmin"


@contextmanager
def gitea_error(status: int):
    """Assert the wrapped call fails with this Gitea status.

    Used where the op cannot succeed in the test environment (no runner, no
    signing key, nothing orphaned to adopt). The message body is deliberately
    not asserted: Gitea's prose is not this package's contract.
    """
    with pytest.raises(ToolError, match=f"API {status} "):
        yield


def _ok(agent, group: str, op: str, **params) -> None:
    """Call a delete-style op and assert it succeeded."""
    assert agent.op(group, op, **params) == {"status": "ok"}


def _remove_planted(agent, name: str) -> None:
    """Remove a planted repository in whatever form it is left: on disk only, adopted, or gone."""
    if f"{ADMIN_USER}/{name}" in agent.op("gitea_admin_read", "AdminUnadoptedList"):
        _ok(agent, "gitea_admin_write", "AdminDeleteUnadoptedRepository", owner=ADMIN_USER, repo=name)
        return
    if agent.op("gitea_read", "RepoSearch", q=name):
        _ok(agent, "gitea_delete", "RepoDelete", owner=ADMIN_USER, repo=name)


@pytest.mark.usefixtures("configure_env")
class TestAgentWorkflow:
    """Sequential test simulating a full agent workflow."""

    # Shared state between tests
    repo_name = "agent-test-repo"
    owner = ADMIN_USER

    # Will be populated by tests
    label_id = None
    milestone_id = None
    issue_index = None
    issue_comment_id = None
    pr_index = None
    tag_name = None
    release_id = None
    webhook_id = None
    org_name = None
    team_id = None
    second_issue_index = None
    filter_issue_index = None
    workflow_run_id = None

    def _issue(self, agent, index=None):
        """Read one issue back, to assert the effect of the op just called."""
        return agent.op("gitea_read", "IssueGetIssue",
            owner=self.owner, repo=self.repo_name,
            index=self.issue_index if index is None else index,
        )

    # ── 1. Connection & General ───────────────────────────────

    def test_01_version(self, agent):
        """Agent checks Gitea version."""
        result = agent.tool("gitea_version")
        assert "service" in result

    def test_02_current_user(self, agent):
        """Agent verifies its identity."""
        result = agent.op("gitea_read", "UserGetCurrent")
        assert result["login"] == ADMIN_USER

    def test_03_user_settings(self, agent):
        """Agent reads and updates user settings."""
        settings = agent.op("gitea_read", "GetUserSettings")
        # Values depend on earlier runs of test_313; the keys are the contract.
        assert {"language", "theme", "full_name"} <= set(settings)

    def test_04_search_users(self, agent):
        """Agent searches for users."""
        result = agent.op("gitea_read", "UserSearch", q=ADMIN_USER)
        # Result format: {"data": [...], "ok": true} or just a list
        users = result.get("data", result) if isinstance(result, dict) else result
        assert any(u["login"] == ADMIN_USER for u in (users if isinstance(users, list) else [users]))

    def test_05_get_user(self, agent):
        """Agent gets user profile."""
        result = agent.op("gitea_read", "UserGet", username=ADMIN_USER)
        assert result["login"] == ADMIN_USER

    # ── 2. Repository ─────────────────────────────────────────

    def test_10_create_repo(self, agent):
        """Agent creates a test repository."""
        result = agent.op("gitea_write", "CreateCurrentUserRepo",
            name=self.repo_name,
            description="Test repo for agent workflow",
            private=False,
            auto_init=True,
            default_branch="main",
        )
        assert result["name"] == self.repo_name
        assert result["owner"]["login"] == ADMIN_USER

    def test_11_get_repo(self, agent):
        """Agent verifies the repo exists."""
        result = agent.op("gitea_read", "RepoGet", owner=self.owner, repo=self.repo_name)
        assert result["name"] == self.repo_name

    def test_12_edit_repo(self, agent):
        """Agent updates repo description."""
        result = agent.op("gitea_write", "RepoEdit",
            owner=self.owner,
            repo=self.repo_name,
            description="Updated by agent",
            has_issues=True,
            has_wiki=True,
        )
        assert result["description"] == "Updated by agent"

    def test_13_search_repos(self, agent):
        """Agent searches for repos."""
        result = agent.op("gitea_read", "RepoSearch", q="agent-test")
        assert self.repo_name in [r["full_name"].split("/")[1] for r in result]

    def test_14_repo_topics(self, agent):
        """Agent sets and reads topics."""
        agent.op("gitea_write", "RepoUpdateTopics",
            owner=self.owner,
            repo=self.repo_name,
            topics=["test", "mcp", "automation"],
        )
        result = agent.op("gitea_read", "RepoListTopics", owner=self.owner, repo=self.repo_name)
        topics = result.get("topics", result) if isinstance(result, dict) else result
        assert "test" in topics

    def test_15_star_unstar(self, agent):
        """Agent stars and unstars the repo."""
        agent.op("gitea_write", "UserCurrentPutStar", owner=self.owner, repo=self.repo_name)
        agent.op("gitea_delete", "UserCurrentDeleteStar", owner=self.owner, repo=self.repo_name)

    # ── 3. Files ──────────────────────────────────────────────

    def test_20_create_file(self, agent):
        """Agent creates a file in the repo."""
        result = agent.op("gitea_write", "RepoCreateFile",
            owner=self.owner,
            repo=self.repo_name,
            filepath="src/hello.py",
            content='print("Hello from agent!")\n',
            message="Add hello.py via agent",
        )
        assert result["content"]["name"] == "hello.py"

    def test_21_get_file_content(self, agent):
        """Agent reads the file back."""
        result = agent.op("gitea_read", "RepoGetContents",
            owner=self.owner,
            repo=self.repo_name,
            filepath="src/hello.py",
        )
        assert result["name"] == "hello.py"
        assert result.get("content") is not None  # base64 content
        TestAgentWorkflow._file_sha = result["sha"]

    def test_22_update_file(self, agent):
        """Agent updates the file."""
        result = agent.op("gitea_write", "RepoUpdateFile",
            owner=self.owner,
            repo=self.repo_name,
            filepath="src/hello.py",
            content='print("Updated by agent!")\n',
            message="Update hello.py via agent",
            sha=TestAgentWorkflow._file_sha,
        )
        assert result["content"]["name"] == "hello.py"

    def test_23_get_directory(self, agent):
        """Agent lists directory contents."""
        result = agent.op("gitea_read", "RepoGetDirContents",
            owner=self.owner,
            repo=self.repo_name,
            filepath="src",
        )
        assert isinstance(result, list)
        assert any(f["name"] == "hello.py" for f in result)

    def test_24_get_raw_file(self, agent):
        """Agent reads raw file content."""
        result = agent.text("gitea_read", "RepoGetRawFile",
            owner=self.owner,
            repo=self.repo_name,
            filepath="src/hello.py",
        )
        assert "Updated by agent" in result

    def test_25_create_more_files(self, agent):
        """Agent creates additional files for later use."""
        agent.op("gitea_write", "RepoCreateFile",
            owner=self.owner,
            repo=self.repo_name,
            filepath="docs/README.md",
            content="# Documentation\n\nThis is the docs folder.\n",
            message="Add docs/README.md",
        )
        agent.op("gitea_write", "RepoCreateFile",
            owner=self.owner,
            repo=self.repo_name,
            filepath=".gitea/workflows/test.yml",
            content="""name: Test
on:
  workflow_dispatch:
    inputs:
      greeting:
        description: 'Greeting message'
        required: false
        default: 'hello'
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: echo "Agent test workflow - ${{ inputs.greeting }}"
""",
            message="Add test workflow",
        )

    # ── 4. Branches ───────────────────────────────────────────

    def test_30_list_branches(self, agent):
        """Agent lists branches."""
        result = agent.op("gitea_read", "RepoListBranches", owner=self.owner, repo=self.repo_name)
        assert isinstance(result, list)
        assert any(b["name"] == "main" for b in result)

    def test_31_create_branch(self, agent):
        """Agent creates a feature branch."""
        result = agent.op("gitea_write", "RepoCreateBranch",
            owner=self.owner,
            repo=self.repo_name,
            new_branch_name="feature/agent-changes",
            old_ref_name="main",
        )
        assert result["name"] == "feature/agent-changes"

    def test_32_get_branch(self, agent):
        """Agent gets branch info."""
        result = agent.op("gitea_read", "RepoGetBranch",
            owner=self.owner,
            repo=self.repo_name,
            branch="feature/agent-changes",
        )
        assert result["name"] == "feature/agent-changes"

    def test_33_create_file_in_branch(self, agent):
        """Agent creates a file in the feature branch."""
        agent.op("gitea_write", "RepoCreateFile",
            owner=self.owner,
            repo=self.repo_name,
            filepath="src/feature.py",
            content='def new_feature():\n    return "implemented by agent"\n',
            message="Add feature.py in feature branch",
            branch="feature/agent-changes",
        )

    # ── 5. Commits ────────────────────────────────────────────

    def test_35_list_commits(self, agent):
        """Agent lists commits."""
        result = agent.op("gitea_read", "RepoGetAllCommits", owner=self.owner, repo=self.repo_name)
        assert len(result["items"]) >= 1

    def test_36_compare_commits(self, agent):
        """Agent compares branches."""
        result = agent.op("gitea_read", "RepoCompareDiff",
            owner=self.owner,
            repo=self.repo_name,
            basehead="main...feature/agent-changes",
        )
        assert "commits" in result

    # ── 6. Labels & Milestones ────────────────────────────────

    def test_40_create_label(self, agent):
        """Agent creates a label."""
        result = agent.op("gitea_write", "IssueCreateLabel",
            owner=self.owner,
            repo=self.repo_name,
            name="bug",
            color="#d73a4a",
            description="Something isn't working",
        )
        TestAgentWorkflow.label_id = result["id"]
        assert result["name"] == "bug"

    def test_41_list_labels(self, agent):
        """Agent lists labels."""
        result = agent.op("gitea_read", "IssueListLabels", owner=self.owner, repo=self.repo_name)
        assert any(label["name"] == "bug" for label in result)

    def test_42_create_milestone(self, agent):
        """Agent creates a milestone."""
        result = agent.op("gitea_write", "IssueCreateMilestone",
            owner=self.owner,
            repo=self.repo_name,
            title="v1.0",
            description="First release milestone",
        )
        TestAgentWorkflow.milestone_id = result["id"]
        assert result["title"] == "v1.0"

    def test_43_list_milestones(self, agent):
        """Agent lists milestones."""
        result = agent.op("gitea_read", "IssueGetMilestonesList", owner=self.owner, repo=self.repo_name)
        assert any(m["title"] == "v1.0" for m in result)

    # ── 7. Issues (full lifecycle) ────────────────────────────

    def test_50_create_issue(self, agent):
        """Agent creates an issue with labels and milestone."""
        result = agent.op("gitea_write", "CreateIssue",
            owner=self.owner,
            repo=self.repo_name,
            title="Fix the bug in hello.py",
            body="<brief>Fix greeting message in hello.py</brief>\nThe greeting message needs to be updated.\n\n- [ ] Update message\n- [ ] Add tests",
            labels=[TestAgentWorkflow.label_id],
            milestone_id=TestAgentWorkflow.milestone_id,
        )
        TestAgentWorkflow.issue_index = result["number"]
        assert result["title"] == "Fix the bug in hello.py"

    def test_51_get_issue(self, agent):
        """Agent reads the issue back."""
        result = agent.op("gitea_read", "IssueGetIssue",
            owner=self.owner,
            repo=self.repo_name,
            index=self.issue_index,
        )
        assert result["number"] == self.issue_index

    def test_52_edit_issue(self, agent):
        """Agent updates the issue."""
        result = agent.op("gitea_write", "EditIssue",
            owner=self.owner,
            repo=self.repo_name,
            index=self.issue_index,
            title="Fix the bug in hello.py [Updated]",
            assignees=[ADMIN_USER],
        )
        assert "Updated" in result["title"]

    def test_53_issue_comment(self, agent):
        """Agent adds a comment."""
        result = agent.op("gitea_write", "IssueCreateComment",
            owner=self.owner,
            repo=self.repo_name,
            index=self.issue_index,
            body="I'm working on this. The fix is in the feature branch.",
        )
        TestAgentWorkflow.issue_comment_id = result["id"]
        assert "working on this" in result["body"]

    def test_54_edit_comment(self, agent):
        """Agent edits the comment."""
        result = agent.op("gitea_write", "IssueEditComment",
            owner=self.owner,
            repo=self.repo_name,
            id=self.issue_comment_id,
            body="I'm working on this. The fix is ready in feature/agent-changes.",
        )
        assert "ready" in result["body"]

    def test_55_issue_labels(self, agent):
        """Agent manages issue labels."""
        labels = agent.op("gitea_read", "IssueGetLabels",
            owner=self.owner,
            repo=self.repo_name,
            index=self.issue_index,
        )
        assert len(labels) >= 1

    def test_56_set_deadline(self, agent):
        """Agent sets a deadline."""
        result = agent.op("gitea_write", "IssueEditIssueDeadline",
            owner=self.owner,
            repo=self.repo_name,
            index=self.issue_index,
            due_date="2030-12-31T23:59:59Z",
        )
        assert result["due_date"].startswith("2030-12-31")

    def test_57_issue_reactions(self, agent):
        """Agent adds and lists reactions."""
        agent.op("gitea_write", "IssuePostIssueReaction",
            owner=self.owner,
            repo=self.repo_name,
            index=self.issue_index,
            content="+1",
        )
        reactions = agent.op("gitea_read", "IssueGetIssueReactions",
            owner=self.owner,
            repo=self.repo_name,
            index=self.issue_index,
        )
        assert isinstance(reactions, list)
        assert len(reactions) >= 1

    def test_58_comment_reactions(self, agent):
        """Agent adds reaction to a comment."""
        agent.op("gitea_write", "IssuePostCommentReaction",
            owner=self.owner,
            repo=self.repo_name,
            id=self.issue_comment_id,
            content="heart",
        )
        reactions = agent.op("gitea_read", "IssueGetCommentReactions",
            owner=self.owner,
            repo=self.repo_name,
            id=self.issue_comment_id,
        )
        assert len(reactions) >= 1

    def test_59_time_tracking(self, agent):
        """Agent tracks time on the issue."""
        result = agent.op("gitea_write", "IssueAddTime",
            owner=self.owner,
            repo=self.repo_name,
            index=self.issue_index,
            time=3600,  # 1 hour
        )
        assert result["time"] == 3600

        times = agent.op("gitea_read", "IssueTrackedTimes",
            owner=self.owner,
            repo=self.repo_name,
            index=self.issue_index,
        )
        assert len(times) >= 1

    def test_60_issue_dependencies(self, agent):
        """Agent creates a second issue, sets and clears a dependency."""
        # Create a second issue
        result = agent.op("gitea_write", "CreateIssue",
            owner=self.owner,
            repo=self.repo_name,
            title="Prerequisite task",
            body="<brief>Prerequisite task for dependency test</brief>\nThis must be done first",
        )
        TestAgentWorkflow.second_issue_index = result["number"]

        dep = {
            "owner": self.owner, "repo": self.repo_name,
            "index": self.issue_index, "depends_on_id": self.second_issue_index,
        }

        def listed():
            return agent.op("gitea_read", "IssueListIssueDependencies",
                owner=self.owner, repo=self.repo_name, index=self.issue_index,
            )

        agent.op("gitea_write", "AddIssueDependency", **dep)
        assert [d["number"] for d in listed()] == [self.second_issue_index]

        # Remove it again: an open dependency would block closing the issue
        # later in the workflow (Gitea returns 412 on close).
        agent.op("gitea_delete", "RemoveIssueDependency", **dep)
        assert listed() == []

    def test_61_pin_lock_issue(self, agent):
        """Agent pins and locks an issue."""
        agent.op("gitea_write", "PinIssue",
            owner=self.owner,
            repo=self.repo_name,
            index=self.issue_index,
        )
        agent.op("gitea_write", "IssueLockIssue",
            owner=self.owner,
            repo=self.repo_name,
            index=self.issue_index,
        )
        issue = self._issue(agent)
        assert issue["pin_order"] == 1  # stays pinned until test_223 unpins
        assert issue["is_locked"] is True

        # Unlock it so we can still work with it
        agent.op("gitea_delete", "IssueUnlockIssue",
            owner=self.owner,
            repo=self.repo_name,
            index=self.issue_index,
        )
        assert self._issue(agent)["is_locked"] is False

    def test_62_search_issues(self, agent):
        """Agent searches issues."""
        result = agent.op("gitea_read", "IssueListIssues",
            owner=self.owner,
            repo=self.repo_name,
        )
        assert len(result["items"]) >= 1

    def _assert_filter_excludes(self, agent, **filters):
        """Assert the filter keeps the first issue and drops the control issue.

        Both must show up unfiltered, so a filter that excludes everything (or
        nothing) fails instead of passing on a one-sided positive check.
        """
        def numbers(**params):
            return [i["number"] for i in agent.op("gitea_read", "IssueListIssues",
                owner=self.owner, repo=self.repo_name, **params,
            )["items"]]

        unfiltered = numbers()
        assert self.issue_index in unfiltered
        assert self.filter_issue_index in unfiltered

        filtered = numbers(**filters)
        assert self.issue_index in filtered
        assert self.filter_issue_index not in filtered

    def test_63_list_issues_milestone_filter(self, agent):
        """Agent filters issues by milestone: issues without it must drop out."""
        created = agent.op("gitea_write", "CreateIssue",
            owner=self.owner,
            repo=self.repo_name,
            title="Filter control task",
            body="<brief>Control issue with no milestone and no assignee</brief>\nExists to prove the list_issues filters exclude non-matching issues.",
        )
        TestAgentWorkflow.filter_issue_index = created["number"]
        self._assert_filter_excludes(agent, milestones="v1.0")

    def test_64_list_issues_assignee_filter(self, agent):
        """Agent filters issues by assignee: unassigned issues must drop out."""
        agent.op("gitea_write", "EditIssue",
            owner=self.owner,
            repo=self.repo_name,
            index=self.issue_index,
            assignees=[ADMIN_USER],
        )
        self._assert_filter_excludes(agent, assigned_by=ADMIN_USER)

    # ── 8. Pull Requests ──────────────────────────────────────

    def test_70_create_pr(self, agent):
        """Agent creates a pull request."""
        result = agent.op("gitea_write", "RepoCreatePullRequest",
            owner=self.owner,
            repo=self.repo_name,
            title="Add new feature",
            head="feature/agent-changes",
            base="main",
            body=f"<brief>Add new feature</brief>\n\nCloses #{self.issue_index}",
        )
        TestAgentWorkflow.pr_index = result["number"]
        assert result["title"] == "Add new feature"

    def test_71_get_pr(self, agent):
        """Agent reads the PR."""
        result = agent.op("gitea_read", "RepoGetPullRequest",
            owner=self.owner,
            repo=self.repo_name,
            index=self.pr_index,
        )
        assert result["number"] == self.pr_index

    def test_72_list_prs(self, agent):
        """Agent lists PRs."""
        result = agent.op("gitea_read", "RepoListPullRequests",
            owner=self.owner,
            repo=self.repo_name,
            state="open",
        )
        assert any(pr["number"] == self.pr_index for pr in result)

    def test_73_pr_files(self, agent):
        """Agent checks what files changed in the PR."""
        result = agent.op("gitea_read", "RepoGetPullRequestFiles",
            owner=self.owner,
            repo=self.repo_name,
            index=self.pr_index,
        )
        assert isinstance(result, list)
        assert len(result) >= 1

    def test_74_pr_diff(self, agent):
        """Agent reads the PR diff."""
        result = agent.text("gitea_read", "RepoDownloadPullDiffOrPatch",
            owner=self.owner,
            repo=self.repo_name,
            index=self.pr_index,
            diffType="diff",
        )
        assert "diff" in result.lower() or "@@" in result

    def test_75_pr_commits(self, agent):
        """Agent lists PR commits."""
        result = agent.op("gitea_read", "RepoGetPullRequestCommits",
            owner=self.owner,
            repo=self.repo_name,
            index=self.pr_index,
        )
        assert isinstance(result, list)
        assert len(result) >= 1

    def test_76_create_review(self, agent):
        """Agent comments on its own PR — Gitea allows COMMENT reviews there
        (only APPROVED / REQUEST_CHANGES are refused on your own PR)."""
        result = agent.op("gitea_write", "RepoCreatePullReview",
            owner=self.owner,
            repo=self.repo_name,
            index=self.pr_index,
            body="LGTM! The feature looks good.",
            event="COMMENT",
        )
        TestAgentWorkflow._review_id = result["id"]
        assert result["state"] == "COMMENT"
        assert result["body"] == "LGTM! The feature looks good."

    def test_77_list_reviews(self, agent):
        """Agent lists reviews."""
        result = agent.op("gitea_read", "RepoListPullReviews",
            owner=self.owner,
            repo=self.repo_name,
            index=self.pr_index,
        )
        assert [r["id"] for r in result] == [TestAgentWorkflow._review_id]

    def test_78_merge_pr(self, agent):
        """Agent merges the PR."""
        # Gitea's `mergeable` flag is computed asynchronously after PR
        # creation. POSTing to /merge while it's still null returns a
        # misleading 405 with body `{"message": "Please try again later"}`.
        # Wait for the flag to converge before attempting the merge — and
        # raise loudly if it goes False or times out so the test failure
        # mode is "Gitea told us no" rather than "405 in the middle of the
        # test for unclear reasons."
        wait_for_pr_mergeable(agent, self.owner, self.repo_name, self.pr_index)

        agent.op("gitea_execute", "RepoMergePullRequest",
            owner=self.owner,
            repo=self.repo_name,
            index=self.pr_index,
            do="merge",
            delete_branch_after_merge=True,
        )
        # Verify PR is merged
        pr = agent.op("gitea_read", "RepoGetPullRequest",
            owner=self.owner,
            repo=self.repo_name,
            index=self.pr_index,
        )
        assert pr["merged"] is True or pr["state"] == "closed"

    # ── 9. Tags & Releases ────────────────────────────────────

    def test_80_create_tag(self, agent):
        """Agent creates a tag."""
        result = agent.op("gitea_write", "RepoCreateTag",
            owner=self.owner,
            repo=self.repo_name,
            tag_name="v1.0.0",
            message="First release",
        )
        TestAgentWorkflow.tag_name = "v1.0.0"
        assert result["name"] == "v1.0.0"

    def test_81_list_tags(self, agent):
        """Agent lists tags."""
        result = agent.op("gitea_read", "RepoListTags", owner=self.owner, repo=self.repo_name)
        assert any(t["name"] == "v1.0.0" for t in result)

    def test_82_create_release(self, agent):
        """Agent creates a release."""
        result = agent.op("gitea_write", "RepoCreateRelease",
            owner=self.owner,
            repo=self.repo_name,
            tag_name="v1.0.0",
            name="Release v1.0.0",
            body="## Changes\n\n- Added new feature\n- Fixed bugs",
        )
        TestAgentWorkflow.release_id = result["id"]
        assert result["name"] == "Release v1.0.0"

    def test_83_get_release(self, agent):
        """Agent reads the release."""
        result = agent.op("gitea_read", "RepoGetRelease",
            owner=self.owner,
            repo=self.repo_name,
            id=self.release_id,
        )
        assert result["name"] == "Release v1.0.0"

    def test_84_edit_release(self, agent):
        """Agent updates the release."""
        result = agent.op("gitea_write", "RepoEditRelease",
            owner=self.owner,
            repo=self.repo_name,
            id=self.release_id,
            body="## Changes\n\n- Added new feature\n- Fixed bugs\n- Updated by agent",
        )
        assert "Updated by agent" in result["body"]

    # ── 10. Wiki ──────────────────────────────────────────────

    def test_90_create_wiki(self, agent):
        """Agent creates a wiki page."""
        result = agent.op("gitea_write", "RepoCreateWikiPage",
            owner=self.owner,
            repo=self.repo_name,
            title="Home",
            content="# Welcome\n\nThis wiki was created by the agent.\n",
            message="Create wiki home page",
        )
        assert result["title"] == "Home"

    def test_91_get_wiki(self, agent):
        """Agent reads the wiki page."""
        result = agent.op("gitea_read", "RepoGetWikiPage",
            owner=self.owner,
            repo=self.repo_name,
            pageName="Home",
        )
        assert result["title"] == "Home"

    def test_92_edit_wiki(self, agent):
        """Agent edits the wiki page."""
        agent.op("gitea_write", "RepoEditWikiPage",
            owner=self.owner,
            repo=self.repo_name,
            pageName="Home",
            title="Home",
            content="# Welcome\n\nThis wiki was updated by the agent.\n",
            message="Update wiki home page",
        )
        page = agent.op("gitea_read", "RepoGetWikiPage", owner=self.owner, repo=self.repo_name, pageName="Home")
        assert "updated by the agent" in base64.b64decode(page["content_base64"]).decode()

    def test_93_list_wiki(self, agent):
        """Agent lists wiki pages."""
        result = agent.op("gitea_read", "RepoGetWikiPages", owner=self.owner, repo=self.repo_name)
        assert isinstance(result, list)
        assert len(result) >= 1

    # ── 11. Webhooks ──────────────────────────────────────────

    def test_95_create_webhook(self, agent):
        """Agent creates a webhook."""
        result = agent.op("gitea_admin_write", "CreateRepoWebhook",
            owner=self.owner,
            repo=self.repo_name,
            config={"url": "https://httpbin.org/post", "content_type": "json"},
            events=["push", "pull_request"],
        )
        TestAgentWorkflow.webhook_id = result["id"]
        assert result["active"] is True

    def test_96_list_webhooks(self, agent):
        """Agent lists webhooks."""
        result = agent.op("gitea_read", "RepoListHooks",
            owner=self.owner,
            repo=self.repo_name,
        )
        assert any(h["id"] == self.webhook_id for h in result)

    def test_97_delete_webhook(self, agent):
        """Agent deletes the webhook."""
        agent.op("gitea_admin_write", "RepoDeleteHook",
            owner=self.owner,
            repo=self.repo_name,
            id=self.webhook_id,
        )

    # ── 12. Commit Statuses ───────────────────────────────────

    def test_100_create_commit_status(self, agent):
        """Agent creates a commit status."""
        # Get latest commit SHA
        commits = agent.op("gitea_read", "RepoGetAllCommits", owner=self.owner, repo=self.repo_name)
        sha = commits["items"][0]["sha"]

        result = agent.op("gitea_write", "RepoCreateStatus",
            owner=self.owner,
            repo=self.repo_name,
            sha=sha,
            state="success",
            description="All tests passed",
            context="ci/agent-test",
            target_url="https://example.com/builds/1",
        )
        assert result["status"] == "success"

    def test_101_get_combined_status(self, agent):
        """Agent checks combined commit status."""
        result = agent.op("gitea_read", "RepoGetCombinedStatusByRef",
            owner=self.owner,
            repo=self.repo_name,
            ref="main",
        )
        assert result["state"] == "success"

    # ── 13. Actions / CI ──────────────────────────────────────

    def test_110_action_variables(self, agent):
        """Agent manages Action variables."""
        agent.op("gitea_write", "CreateRepoVariable",
            owner=self.owner,
            repo=self.repo_name,
            variablename="TEST_VAR",
            value="hello_from_agent",
        )
        var = agent.op("gitea_read", "GetRepoVariable",
            owner=self.owner,
            repo=self.repo_name,
            variablename="TEST_VAR",
        )
        assert var["data"] == "hello_from_agent"

        agent.op("gitea_write", "UpdateRepoVariable",
            owner=self.owner,
            repo=self.repo_name,
            variablename="TEST_VAR",
            value="updated_by_agent",
            description="",
        )
        assert agent.op("gitea_read", "GetRepoVariable",
            owner=self.owner,
            repo=self.repo_name,
            variablename="TEST_VAR",
        )["data"] == "updated_by_agent"

        variables = agent.op("gitea_read", "GetRepoVariablesList",
            owner=self.owner,
            repo=self.repo_name,
        )
        assert [v["name"] for v in variables] == ["TEST_VAR"]

        agent.op("gitea_delete", "DeleteRepoVariable",
            owner=self.owner,
            repo=self.repo_name,
            variablename="TEST_VAR",
        )
        assert agent.op("gitea_read", "GetRepoVariablesList",
            owner=self.owner,
            repo=self.repo_name,
        ) == []

    def test_111_action_secrets(self, agent):
        """Agent manages Action secrets."""
        agent.op("gitea_write", "UpdateRepoSecret",
            owner=self.owner,
            repo=self.repo_name,
            secretname="TEST_SECRET",
            data="super_secret_value",
            description="",
        )

        secrets = agent.op("gitea_read", "RepoListActionsSecrets",
            owner=self.owner,
            repo=self.repo_name,
        )
        assert [sec["name"] for sec in secrets] == ["TEST_SECRET"]

        agent.op("gitea_delete", "DeleteRepoSecret",
            owner=self.owner,
            repo=self.repo_name,
            secretname="TEST_SECRET",
        )
        assert agent.op("gitea_read", "RepoListActionsSecrets",
            owner=self.owner,
            repo=self.repo_name,
        ) == []

    def test_112_list_workflows(self, agent):
        """Agent lists workflows."""
        result = agent.op("gitea_read", "ActionsListRepositoryWorkflows", owner=self.owner, repo=self.repo_name)
        assert [w["path"] for w in result["workflows"]] == [
            ".gitea/workflows/test.yml"
        ]

    def test_113_dispatch_workflow(self, agent):
        """Agent dispatches a workflow and reads back the queued run."""
        agent.op("gitea_execute", "ActionsDispatchWorkflow",
            owner=self.owner,
            repo=self.repo_name,
            workflow_id="test.yml",
            ref="main",
            inputs={"greeting": "hello from agent test"},
        )
        run = wait_for_workflow_run(agent, self.owner, self.repo_name)
        TestAgentWorkflow.workflow_run_id = run["id"]
        assert run["event"] == "workflow_dispatch"
        assert run["path"] == "test.yml@refs/heads/main"
        # No act_runner is registered, so the run never leaves the queue.
        assert run["status"] == "queued"

    # ── 14. Organization & Teams ──────────────────────────────

    def test_120_create_org(self, agent):
        """Agent creates an organization."""
        TestAgentWorkflow.org_name = "test-org-agent"
        result = agent.op("gitea_write", "OrgCreate",
            username=self.org_name,
            full_name="Test Organization",
            description="Created by agent for testing",
            visibility="public",
        )
        assert result["name"] == self.org_name or result["username"] == self.org_name

    def test_121_get_org(self, agent):
        """Agent reads the org."""
        result = agent.op("gitea_read", "OrgGet", org=self.org_name)
        assert result["name"] == self.org_name or result["username"] == self.org_name

    def test_122_edit_org(self, agent):
        """Agent updates the org."""
        result = agent.op("gitea_write", "OrgEdit",
            org=self.org_name,
            description="Updated by agent",
        )
        assert result["description"] == "Updated by agent"

    def test_123_list_orgs(self, agent):
        """Agent lists orgs."""
        result = agent.op("gitea_read", "OrgListCurrentUserOrgs")
        assert isinstance(result, list)

    def test_124_create_team(self, agent):
        """Agent creates a team."""
        result = agent.op("gitea_admin_write", "OrgCreateTeam",
            org=self.org_name,
            name="developers",
            description="Dev team",
            units_map={"repo.code": "write", "repo.issues": "write", "repo.pulls": "write"},
        )
        TestAgentWorkflow.team_id = result["id"]
        assert result["name"] == "developers"

    def test_125_get_team(self, agent):
        """Agent reads the team."""
        result = agent.op("gitea_read", "OrgGetTeam", id=self.team_id)
        assert result["name"] == "developers"

    def test_126_list_teams(self, agent):
        """Agent lists org teams."""
        result = agent.op("gitea_read", "OrgListTeams", org=self.org_name)
        assert sorted(t["name"] for t in result) == ["Owners", "developers"]

    def test_127_team_members(self, agent):
        """Agent adds and lists team members."""
        agent.op("gitea_admin_write", "OrgAddTeamMember",
            id=self.team_id,
            username=ADMIN_USER,
        )
        members = agent.op("gitea_read", "OrgListTeamMembers", id=self.team_id)
        assert [m["login"] for m in members] == [ADMIN_USER]

    def test_128_org_labels(self, agent):
        """Agent manages org labels."""
        result = agent.op("gitea_write", "OrgCreateLabel",
            org=self.org_name,
            name="priority:high",
            color="#ff0000",
            description="High priority",
        )
        assert result["name"] == "priority:high"

        labels = agent.op("gitea_read", "OrgListLabels", org=self.org_name)
        assert any(label["name"] == "priority:high" for label in labels)

    # ── 15. Notifications ─────────────────────────────────────

    def test_130_notifications(self, agent):
        """Agent checks notifications."""
        result = agent.op("gitea_read", "NotifyGetList")
        assert isinstance(result, list)

    # ── 16. Admin ─────────────────────────────────────────────

    def test_140_admin_list_users(self, agent):
        """Agent lists all users (admin)."""
        result = agent.op("gitea_admin_read", "AdminSearchUsers")
        assert isinstance(result, list)
        assert any(u["login"] == ADMIN_USER for u in result)

    def test_141_admin_create_user(self, agent):
        """Agent creates a user (admin)."""
        result = agent.op("gitea_admin_write", "AdminCreateUser",
            username="testuser2",
            email="user2@test.local",
            password="testuser1234",
            must_change_password=False,
        )
        assert result["login"] == "testuser2"

    def test_142_admin_edit_user(self, agent):
        """Agent edits a user (admin)."""
        result = agent.op("gitea_admin_write", "AdminEditUser",
            username="testuser2",
            login_name="testuser2",
            active=True,
        )
        assert result["login"] == "testuser2"
        assert result["login_name"] == "testuser2"

    # ── 17. Misc ──────────────────────────────────────────────

    def test_150_render_markdown(self, agent):
        """Agent renders markdown."""
        result = agent.text("gitea_read", "RenderMarkdown", Text="# Hello\n\n**Bold** text")
        assert "<strong>Bold</strong>" in result
        assert ">Hello</h1>" in result

    def test_151_search_topics(self, agent):
        """Agent searches topics."""
        result = agent.op("gitea_read", "TopicSearch", q="test")
        # 'test' is one of the topics set on the repo in test_14.
        assert "test" in [t["topic_name"] for t in result]

    def test_152_gitignore_templates(self, agent):
        """Agent lists gitignore templates."""
        result = agent.op("gitea_read", "ListGitignoresTemplates")
        assert isinstance(result, list)
        assert len(result) > 0

    def test_153_license_templates(self, agent):
        """Agent lists license templates."""
        result = agent.op("gitea_read", "ListLicenseTemplates")
        assert isinstance(result, list)
        assert len(result) > 0

    # ── 18. New tools: Topics/Stars/Watchers ────────────────

    def test_160_add_delete_topic(self, agent):
        """Agent adds and removes individual topics."""
        agent.op("gitea_write", "RepoAddTopic",
            owner=self.owner, repo=self.repo_name, topic="agent-topic",
        )
        topics = agent.op("gitea_read", "RepoListTopics", owner=self.owner, repo=self.repo_name)
        topic_list = topics.get("topics", topics) if isinstance(topics, dict) else topics
        assert "agent-topic" in topic_list
        agent.op("gitea_delete", "RepoDeleteTopic",
            owner=self.owner, repo=self.repo_name, topic="agent-topic",
        )

    def test_161_star_list_watchers(self, agent):
        """Agent stars, watches, and lists watchers."""
        agent.op("gitea_write", "UserCurrentPutStar", owner=self.owner, repo=self.repo_name)
        starred = agent.op("gitea_read", "UserCurrentListStarred")
        assert isinstance(starred, list)
        agent.op("gitea_delete", "UserCurrentDeleteStar", owner=self.owner, repo=self.repo_name)

        agent.op("gitea_write", "UserCurrentPutSubscription", owner=self.owner, repo=self.repo_name)
        subs = agent.op("gitea_read", "UserCurrentListSubscriptions")
        assert isinstance(subs, list)
        watchers = agent.op("gitea_read", "RepoListSubscribers", owner=self.owner, repo=self.repo_name)
        assert isinstance(watchers, list)
        agent.op("gitea_delete", "UserCurrentDeleteSubscription", owner=self.owner, repo=self.repo_name)

    # ── 19. New tools: Branch/Tag Protection ─────────────────

    def test_162_branch_protection_crud(self, agent):
        """Agent manages branch protection rules."""
        agent.op("gitea_admin_write", "RepoCreateBranchProtection",
            owner=self.owner, repo=self.repo_name,
            rule_name="main",
        )
        bp = agent.op("gitea_read", "RepoGetBranchProtection",
            owner=self.owner, repo=self.repo_name, name="main",
        )
        assert bp["branch_name"] == "main"
        assert bp["enable_push"] is False

        edited = agent.op("gitea_admin_write", "RepoEditBranchProtection",
            owner=self.owner, repo=self.repo_name, name="main",
            enable_push=True,
        )
        assert edited["enable_push"] is True

        bps = agent.op("gitea_read", "RepoListBranchProtection",
            owner=self.owner, repo=self.repo_name,
        )
        assert [b["branch_name"] for b in bps] == ["main"]

        agent.op("gitea_admin_write", "RepoDeleteBranchProtection",
            owner=self.owner, repo=self.repo_name, name="main",
        )
        assert agent.op("gitea_read", "RepoListBranchProtection",
            owner=self.owner, repo=self.repo_name,
        ) == []

    def test_163_tag_protection_crud(self, agent):
        """Agent manages tag protection rules."""
        # Gitea rejects a rule with both whitelists empty (400).
        result = agent.op("gitea_admin_write", "RepoCreateTagProtection",
            owner=self.owner, repo=self.repo_name,
            name_pattern="v*",
            whitelist_usernames=[ADMIN_USER],
        )
        tp_id = result["id"]
        assert result["name_pattern"] == "v*"
        assert result["whitelist_usernames"] == [ADMIN_USER]

        tp = agent.op("gitea_read", "RepoGetTagProtection",
            owner=self.owner, repo=self.repo_name,
            id=tp_id,
        )
        assert tp["id"] == tp_id

        tps = agent.op("gitea_read", "RepoListTagProtection",
            owner=self.owner, repo=self.repo_name,
        )
        assert [t["id"] for t in tps] == [tp_id]

        agent.op("gitea_admin_write", "RepoDeleteTagProtection",
            owner=self.owner, repo=self.repo_name,
            id=tp_id,
        )
        assert agent.op("gitea_read", "RepoListTagProtection",
            owner=self.owner, repo=self.repo_name,
        ) == []

    # ── 20. New tools: Issue extras ──────────────────────────

    def test_164_issue_timeline(self, agent):
        """Agent gets issue timeline."""
        timeline = agent.op("gitea_read", "IssueGetCommentsAndTimeline",
            owner=self.owner, repo=self.repo_name,
            index=self.issue_index,
        )
        assert isinstance(timeline, list)

    def test_165_delete_issue_deadline(self, agent):
        """Agent removes the deadline set in test_56."""
        agent.op("gitea_delete", "IssueDeleteIssueDeadline",
            owner=self.owner, repo=self.repo_name,
            index=self.issue_index,
        )
        assert self._issue(agent)["due_date"] is None

    def test_166_repo_issue_comments(self, agent):
        """Agent lists all issue comments in repo."""
        comments = agent.op("gitea_read", "IssueGetRepoComments",
            owner=self.owner, repo=self.repo_name,
        )
        assert isinstance(comments, list)

    # ── 21. New tools: Org Webhooks ──────────────────────────

    def test_167_org_webhooks(self, agent):
        """Agent manages org webhooks."""
        result = agent.op("gitea_admin_write", "CreateOrgWebhook",
            org=self.org_name,
            config={"url": "https://httpbin.org/post", "content_type": "json"},
            events=["push"],
        )
        hook_id = result["id"]

        hooks = agent.op("gitea_read", "OrgListHooks", org=self.org_name)
        assert isinstance(hooks, list)

        agent.op("gitea_admin_write", "OrgDeleteHook", org=self.org_name, id=hook_id)

    # ── 22. New tools: Org Actions secrets/variables ─────────

    def test_168_org_action_variables(self, agent):
        """Agent manages org action variables."""
        agent.op("gitea_write", "CreateOrgVariable",
            org=self.org_name,
            variablename="ORG_TEST_VAR",
            value="org_value",
        )
        var = agent.op("gitea_read", "GetOrgVariable",
            org=self.org_name, variablename="ORG_TEST_VAR",
        )
        assert var["data"] == "org_value"

        agent.op("gitea_write", "UpdateOrgVariable",
            org=self.org_name, variablename="ORG_TEST_VAR",
            value="updated_org_value",
            description="",
        )
        assert agent.op("gitea_read", "GetOrgVariable",
            org=self.org_name, variablename="ORG_TEST_VAR",
        )["data"] == "updated_org_value"

        variables = agent.op("gitea_read", "GetOrgVariablesList", org=self.org_name)
        assert [v["name"] for v in variables] == ["ORG_TEST_VAR"]

        agent.op("gitea_delete", "DeleteOrgVariable",
            org=self.org_name, variablename="ORG_TEST_VAR",
        )
        assert agent.op("gitea_read", "GetOrgVariablesList", org=self.org_name) == []

    def test_169_org_action_secrets(self, agent):
        """Agent manages org action secrets."""
        agent.op("gitea_write", "UpdateOrgSecret",
            org=self.org_name,
            secretname="ORG_SECRET",
            data="secret_data",
            description="",
        )

        secrets = agent.op("gitea_read", "OrgListActionsSecrets", org=self.org_name)
        assert [sec["name"] for sec in secrets] == ["ORG_SECRET"]

        agent.op("gitea_delete", "DeleteOrgSecret",
            org=self.org_name, secretname="ORG_SECRET",
        )
        assert agent.op("gitea_read", "OrgListActionsSecrets", org=self.org_name) == []

    # ── 23. New tools: Org members ───────────────────────────

    def test_170_org_membership(self, agent):
        """Agent checks and manages org membership."""
        members = agent.op("gitea_read", "OrgListMembers", org=self.org_name)
        assert [m["login"] for m in members] == [ADMIN_USER]

        agent.op("gitea_read", "OrgIsMember",
            org=self.org_name, username=ADMIN_USER,
        )

        public = agent.op("gitea_read", "OrgListPublicMembers", org=self.org_name)
        assert [m["login"] for m in public] == [ADMIN_USER]

    # ── 24. New tools: User emails/OAuth2/blocks ─────────────

    def test_171_user_emails(self, agent):
        """Agent manages user emails."""
        emails = agent.op("gitea_read", "UserListEmails")
        assert isinstance(emails, list)

    def test_172_user_teams(self, agent):
        """Agent lists user teams."""
        teams = agent.op("gitea_read", "UserListTeams")
        assert isinstance(teams, list)

    def test_173_oauth2_apps(self, agent):
        """Agent manages OAuth2 applications."""
        app = agent.op("gitea_admin_write", "UserCreateOAuth2Application",
            name="test-oauth-app",
            redirect_uris=["https://example.com/callback"],
        )
        app_id = app["id"]

        fetched = agent.op("gitea_read", "UserGetOAuth2Application", id=app_id)
        assert fetched["name"] == "test-oauth-app"

        agent.op("gitea_admin_write", "UserUpdateOAuth2Application",
            id=app_id,
            name="test-oauth-app-updated",
            redirect_uris=["https://example.com/callback"],
            confidential_client=False,
            skip_secondary_authorization=False,
        )

        apps = agent.op("gitea_read", "UserListOAuth2Applications")
        assert app_id in [listed["id"] for listed in apps]

        agent.op("gitea_admin_write", "UserDeleteOAuth2Application", id=app_id)

    def test_174_blocked_users(self, agent):
        """Agent manages blocked users."""
        blocked = agent.op("gitea_read", "UserListBlocks")
        assert isinstance(blocked, list)

    def test_175_check_following(self, agent):
        """Agent checks a following relationship it hasn't established yet."""
        # test_310 covers the positive side after actually following.
        with gitea_error(404):
            agent.op("gitea_read", "UserCheckFollowing",
                username=ADMIN_USER, target="testuser2",
            )

    # ── 25. New tools: Notifications expansion ───────────────

    def test_176_notification_count(self, agent):
        """Agent checks notification count."""
        assert agent.op("gitea_read", "NotifyNewAvailable") == {"new": 0}

    def test_177_repo_notifications(self, agent):
        """Agent lists repo notifications."""
        assert agent.op("gitea_read", "NotifyGetRepoList",
            owner=self.owner, repo=self.repo_name,
        ) == []

    # ── 26. New tools: Repo extras ───────────────────────────

    def test_178_repo_languages(self, agent):
        """Agent gets repo languages."""
        result = agent.op("gitea_read", "RepoGetLanguages",
            owner=self.owner, repo=self.repo_name,
        )
        assert isinstance(result, dict)

    def test_179_repo_assignees_reviewers(self, agent):
        """Agent lists assignees and reviewers."""
        assignees = agent.op("gitea_read", "RepoGetAssignees",
            owner=self.owner, repo=self.repo_name,
        )
        assert isinstance(assignees, list)

    def test_180_collaborator_permission(self, agent):
        """Agent checks collaborator permission."""
        result = agent.op("gitea_read", "RepoGetRepoPermissions",
            owner=self.owner, repo=self.repo_name,
            collaborator=ADMIN_USER,
        )
        assert result["permission"] == "owner"
        assert result["user"]["login"] == ADMIN_USER

    def test_181_repo_refs(self, agent):
        """Agent lists git refs."""
        result = agent.op("gitea_read", "ListRepoRefs",
            owner=self.owner, repo=self.repo_name,
        )
        assert "refs/heads/main" in [r["ref"] for r in result]

    def test_182_git_tree(self, agent):
        """Agent gets git tree."""
        commits = agent.op("gitea_read", "RepoGetAllCommits", owner=self.owner, repo=self.repo_name)
        sha = commits["items"][0]["sha"]
        result = agent.op("gitea_read", "GetTree",
            owner=self.owner, repo=self.repo_name, sha=sha, recursive=True,
        )
        assert "src/hello.py" in [entry["path"] for entry in result["tree"]]

    def test_183_repo_teams(self, agent):
        """Agent lists teams of a user-owned repo — Gitea serves this only for
        org repos (405). The org-repo path is covered in test_330."""
        with gitea_error(405):
            agent.op("gitea_read", "RepoListTeams",
                owner=self.owner, repo=self.repo_name,
            )

    # ── 27. New tools: Admin expansion ───────────────────────

    def test_184_admin_list_repos(self, agent):
        """Agent lists all repos (admin) via search."""
        result = agent.op("gitea_admin_read", "AdminListRepos")
        assert f"{self.owner}/{self.repo_name}" in [r["full_name"] for r in result]

    def test_185_admin_list_emails(self, agent):
        """Agent lists all emails (admin)."""
        result = agent.op("gitea_admin_read", "AdminGetAllEmails")
        assert isinstance(result, list)

    def test_186_admin_cron_jobs(self, agent):
        """Agent lists cron jobs (admin)."""
        result = agent.op("gitea_admin_read", "AdminCronList")
        assert isinstance(result, list)

    # ── 28. New tools: Misc expansion ────────────────────────

    def test_187_gitignore_template_detail(self, agent):
        """Agent gets a specific gitignore template."""
        result = agent.op("gitea_read", "GetGitignoreTemplateInfo", name="Python")
        assert result["name"] == "Python"
        assert "__pycache__/" in result["source"]

    def test_188_license_template_detail(self, agent):
        """Agent gets a specific license template."""
        result = agent.op("gitea_read", "GetLicenseTemplateInfo", name="MIT")
        assert result["key"] == "MIT"
        assert "MIT License" in result["body"]

    # ── 29. Close issue ──────────────────────────────────────

    def test_190_close_issue(self, agent):
        """Agent closes the issue."""
        result = agent.op("gitea_write", "EditIssue",
            owner=self.owner,
            repo=self.repo_name,
            index=self.issue_index,
            state="closed",
        )
        assert result["state"] == "closed"

    # ── 30. Repo extended ops ────────────────────────────────

    def test_191_list_user_repos(self, agent):
        """Agent lists repos for a user."""
        result = agent.op("gitea_read", "UserListRepos", username=ADMIN_USER)
        assert isinstance(result, list)

    def test_192_list_repo_collaborators(self, agent):
        """Agent lists repo collaborators."""
        result = agent.op("gitea_read", "RepoListCollaborators",
            owner=self.owner, repo=self.repo_name,
        )
        assert isinstance(result, list)

    def test_193_add_check_remove_collaborator(self, agent):
        """Agent adds, checks, and removes a collaborator."""
        agent.op("gitea_admin_write", "RepoAddCollaborator",
            owner=self.owner, repo=self.repo_name,
            collaborator="testuser2", permission="write",
        )
        agent.op("gitea_read", "RepoCheckCollaborator",
            owner=self.owner, repo=self.repo_name,
            collaborator="testuser2",
        )
        agent.op("gitea_admin_write", "RepoDeleteCollaborator",
            owner=self.owner, repo=self.repo_name,
            collaborator="testuser2",
        )

    def test_194_fork_and_list_forks(self, agent):
        """Agent forks the repo and lists forks."""
        # Forking as testuser2 needs that user's token; fork to self instead.
        result = agent.op("gitea_write", "CreateFork",
            owner=self.owner, repo=self.repo_name,
            name="agent-test-repo-fork",
        )
        assert result["name"] == "agent-test-repo-fork"
        forks = agent.op("gitea_read", "ListForks",
            owner=self.owner, repo=self.repo_name,
        )
        assert [f["full_name"] for f in forks] == [
            f"{self.owner}/agent-test-repo-fork"
        ]
        agent.op("gitea_delete", "RepoDelete", owner=self.owner, repo="agent-test-repo-fork")

    def test_195_list_repo_activities(self, agent):
        """Agent lists repo activity feed."""
        result = agent.op("gitea_read", "RepoListActivityFeeds",
            owner=self.owner, repo=self.repo_name,
        )
        assert isinstance(result, list)

    def test_196_get_signing_key(self, agent):
        """Agent asks for the instance signing key — the test instance has no
        [repository.signing] key configured, so Gitea says so outright."""
        with gitea_error(404):
            agent.text("gitea_read", "GetSigningKey")

    def test_198_list_repo_reviewers(self, agent):
        """Agent lists repo reviewers."""
        result = agent.op("gitea_read", "RepoGetReviewers",
            owner=self.owner, repo=self.repo_name,
        )
        assert isinstance(result, list)

    def test_199_get_repo_archive(self, agent):
        """Agent downloads a repo archive."""
        result = agent.text("gitea_read", "GetRepoArchive",
            owner=self.owner, repo=self.repo_name,
            archive="main.tar.gz",
        )
        assert len(result) > 0

    def test_200_get_repo_git_notes(self, agent):
        """Agent asks for a git note on a commit that has none."""
        commits = agent.op("gitea_read", "RepoGetAllCommits", owner=self.owner, repo=self.repo_name)
        sha = commits["items"][0]["sha"]
        # Gitea reports a missing note as a missing commit; pushing a real note
        # needs git over SSH/HTTP, which is outside the MCP surface.
        with gitea_error(404):
            agent.op("gitea_read", "RepoGetNote",
                owner=self.owner, repo=self.repo_name, sha=sha,
            )

    # ── 31. Commits extended ──────────────────────────────────

    def test_201_get_commit(self, agent):
        """Agent gets a single commit."""
        commits = agent.op("gitea_read", "RepoGetAllCommits", owner=self.owner, repo=self.repo_name)
        sha = commits["items"][0]["sha"]
        result = agent.op("gitea_read", "RepoGetSingleCommit",
            owner=self.owner, repo=self.repo_name, sha=sha,
        )
        assert result["sha"].startswith(sha[:12])

    def test_202_get_commit_diff(self, agent):
        """Agent gets a commit diff."""
        commits = agent.op("gitea_read", "RepoGetAllCommits", owner=self.owner, repo=self.repo_name)
        sha = commits["items"][0]["sha"]
        result = agent.text("gitea_read", "RepoDownloadCommitDiffOrPatch",
            owner=self.owner, repo=self.repo_name, sha=sha, diffType="diff",
        )
        assert result.startswith("diff --git")

    def test_203_list_commit_statuses(self, agent):
        """Agent lists commit statuses."""
        commits = agent.op("gitea_read", "RepoGetAllCommits", owner=self.owner, repo=self.repo_name)
        sha = commits["items"][0]["sha"]
        result = agent.op("gitea_read", "RepoListStatuses",
            owner=self.owner, repo=self.repo_name, sha=sha,
        )
        assert isinstance(result, list)

    # ── 32. Issues extended ───────────────────────────────────

    def test_210_search_issues(self, agent):
        """Agent searches issues globally.

        The first issue is closed by test_190 and Gitea's default search state
        is 'open', so the query targets the still-open second issue."""
        result = agent.op("gitea_read", "IssueSearchIssues", q="Prerequisite")
        assert (f"{self.owner}/{self.repo_name}", "Prerequisite task") in [
            (i["repo"], i["title"]) for i in result["items"]
        ]

    def test_211_list_issue_comments(self, agent):
        """Agent lists comments on a specific issue."""
        result = agent.op("gitea_read", "IssueGetComments",
            owner=self.owner, repo=self.repo_name,
            index=self.issue_index,
        )
        assert isinstance(result, list)

    def test_212_add_issue_labels(self, agent):
        """Agent adds labels to an issue."""
        result = agent.op("gitea_write", "IssueAddLabel",
            owner=self.owner, repo=self.repo_name,
            index=self.second_issue_index,
            labels=[self.label_id],
        )
        assert isinstance(result, list)

    def test_213_replace_issue_labels(self, agent):
        """Agent replaces all labels on an issue."""
        result = agent.op("gitea_write", "IssueReplaceLabels",
            owner=self.owner, repo=self.repo_name,
            index=self.second_issue_index,
            labels=[self.label_id],
        )
        assert isinstance(result, list)

    def test_214_remove_issue_label(self, agent):
        """Agent removes a label from an issue."""
        agent.op("gitea_delete", "IssueRemoveLabel",
            owner=self.owner, repo=self.repo_name,
            index=self.second_issue_index,
            id=self.label_id,
        )

    def test_215_clear_issue_labels(self, agent):
        """Agent clears all labels from an issue."""
        # Re-add a label first
        agent.op("gitea_write", "IssueAddLabel",
            owner=self.owner, repo=self.repo_name,
            index=self.second_issue_index,
            labels=[self.label_id],
        )
        agent.op("gitea_delete", "IssueClearLabels",
            owner=self.owner, repo=self.repo_name,
            index=self.second_issue_index,
        )

    def test_216_list_issue_dependencies(self, agent):
        """Agent lists issue dependencies (cleared in test_60)."""
        result = agent.op("gitea_read", "IssueListIssueDependencies",
            owner=self.owner, repo=self.repo_name,
            index=self.issue_index,
        )
        assert result == []

    def test_218_issue_subscriptions(self, agent):
        """Agent manages issue subscriptions."""
        agent.op("gitea_write", "IssueAddSubscription",
            owner=self.owner, repo=self.repo_name,
            index=self.second_issue_index,
            user=ADMIN_USER,
        )
        subs = agent.op("gitea_read", "IssueSubscriptions",
            owner=self.owner, repo=self.repo_name,
            index=self.second_issue_index,
        )
        assert isinstance(subs, list)
        agent.op("gitea_delete", "IssueDeleteSubscription",
            owner=self.owner, repo=self.repo_name,
            index=self.second_issue_index,
            user=ADMIN_USER,
        )

    def test_219_stopwatch_ops(self, agent):
        """Agent starts, stops, and deletes a stopwatch."""
        agent.op("gitea_write", "IssueStartStopWatch",
            owner=self.owner, repo=self.repo_name,
            index=self.second_issue_index,
        )
        agent.op("gitea_write", "IssueStopStopWatch",
            owner=self.owner, repo=self.repo_name,
            index=self.second_issue_index,
        )
        # A second start is only possible because the first one was stopped.
        agent.op("gitea_write", "IssueStartStopWatch",
            owner=self.owner, repo=self.repo_name,
            index=self.second_issue_index,
        )
        agent.op("gitea_delete", "IssueDeleteStopWatch",
            owner=self.owner, repo=self.repo_name,
            index=self.second_issue_index,
        )

    def test_220_delete_tracked_time(self, agent):
        """Agent deletes a tracked time entry."""
        times = agent.op("gitea_read", "IssueTrackedTimes",
            owner=self.owner, repo=self.repo_name,
            index=self.issue_index,
        )
        assert len(times) == 1  # the hour logged in test_59
        agent.op("gitea_delete", "IssueDeleteTime",
            owner=self.owner, repo=self.repo_name,
            index=self.issue_index,
            id=times[0]["id"],
        )
        assert agent.op("gitea_read", "IssueTrackedTimes",
            owner=self.owner, repo=self.repo_name,
            index=self.issue_index,
        ) == []

    def test_221_remove_issue_reaction(self, agent):
        """Agent removes the reaction added in test_57."""
        agent.op("gitea_delete", "IssueDeleteIssueReaction",
            owner=self.owner, repo=self.repo_name,
            index=self.issue_index,
            content="+1",
        )
        assert agent.op("gitea_read", "IssueGetIssueReactions",
            owner=self.owner, repo=self.repo_name, index=self.issue_index,
        ) == []

    def test_222_remove_comment_reaction(self, agent):
        """Agent removes the comment reaction added in test_58."""
        agent.op("gitea_delete", "IssueDeleteCommentReaction",
            owner=self.owner, repo=self.repo_name,
            id=self.issue_comment_id,
            content="heart",
        )
        assert agent.op("gitea_read", "IssueGetCommentReactions",
            owner=self.owner, repo=self.repo_name,
            id=self.issue_comment_id,
        ) == []

    def test_223_unpin_issue(self, agent):
        """Agent unpins the issue pinned in test_61."""
        agent.op("gitea_delete", "UnpinIssue",
            owner=self.owner, repo=self.repo_name,
            index=self.issue_index,
        )
        assert self._issue(agent)["pin_order"] == 0

    def test_224_delete_issue_comment(self, agent):
        """Agent deletes an issue comment."""
        # Create a new comment to delete
        result = agent.op("gitea_write", "IssueCreateComment",
            owner=self.owner, repo=self.repo_name,
            index=self.second_issue_index,
            body="Comment to delete",
        )
        agent.op("gitea_delete", "IssueDeleteComment",
            owner=self.owner, repo=self.repo_name,
            id=result["id"],
        )

    # ── 33. Labels & Milestones extended ──────────────────────

    def test_230_edit_repo_label(self, agent):
        """Agent edits a repo label."""
        result = agent.op("gitea_write", "IssueEditLabel",
            owner=self.owner, repo=self.repo_name,
            id=self.label_id,
            name="bug-updated",
            color="#e11d48",
        )
        assert result["name"] == "bug-updated"

    def test_231_get_milestone(self, agent):
        """Agent gets a milestone."""
        result = agent.op("gitea_read", "IssueGetMilestone",
            owner=self.owner, repo=self.repo_name,
            id=str(self.milestone_id),
        )
        assert result["title"] == "v1.0"

    def test_232_edit_milestone(self, agent):
        """Agent edits a milestone."""
        result = agent.op("gitea_write", "IssueEditMilestone",
            owner=self.owner, repo=self.repo_name,
            id=str(self.milestone_id),
            description="Updated milestone description",
        )
        assert "Updated" in result["description"]

    def test_233_edit_org_label(self, agent):
        """Agent edits the label created in test_128."""
        labels = agent.op("gitea_read", "OrgListLabels", org=self.org_name)
        assert [label["name"] for label in labels] == ["priority:high"]
        label_id = labels[0]["id"]
        result = agent.op("gitea_write", "OrgEditLabel",
            org=self.org_name,
            id=label_id,
            name="priority:critical",
            color="#dc2626",
        )
        assert result["name"] == "priority:critical"
        TestAgentWorkflow._org_label_id = label_id

    def test_234_delete_org_label(self, agent):
        """Agent deletes an org label."""
        agent.op("gitea_delete", "OrgDeleteLabel",
            org=self.org_name,
            id=TestAgentWorkflow._org_label_id,
        )
        assert agent.op("gitea_read", "OrgListLabels", org=self.org_name) == []

    # ── 34. PR extended ───────────────────────────────────────

    def test_240_pr_extended_ops(self, agent):
        """Agent tests PR edit, reviewers, review comments, and update branch."""
        # Create a new branch and PR for extended testing
        agent.op("gitea_write", "RepoCreateBranch",
            owner=self.owner, repo=self.repo_name,
            new_branch_name="feature/pr-test-2",
            old_ref_name="main",
        )
        agent.op("gitea_write", "RepoCreateFile",
            owner=self.owner, repo=self.repo_name,
            filepath="src/pr_test2.py",
            content='print("PR test 2")\n',
            message="Add pr_test2.py",
            branch="feature/pr-test-2",
        )
        pr = agent.op("gitea_write", "RepoCreatePullRequest",
            owner=self.owner, repo=self.repo_name,
            title="PR for extended testing",
            head="feature/pr-test-2",
            base="main",
            body="<brief>Testing PR extended ops</brief>",
        )
        pr_idx = pr["number"]
        TestAgentWorkflow._pr2_index = pr_idx

        # edit_pull_request
        edited = agent.op("gitea_write", "RepoEditPullRequest",
            owner=self.owner, repo=self.repo_name,
            index=pr_idx,
            title="PR for extended testing [edited]",
        )
        assert "edited" in edited["title"]

        requested = agent.op("gitea_write", "RepoCreatePullReviewRequests",
            owner=self.owner, repo=self.repo_name,
            index=pr_idx,
            reviewers=["testuser2"],
        )
        assert [r["user"]["login"] for r in requested] == ["testuser2"]

        agent.op("gitea_delete", "RepoDeletePullReviewRequests",
            owner=self.owner, repo=self.repo_name,
            index=pr_idx,
            reviewers=["testuser2"],
        )

        # Gitea answers 500 "HeadBranch is up to date" when there is nothing to
        # pull in, so move base ahead first.
        agent.op("gitea_write", "RepoCreateFile",
            owner=self.owner, repo=self.repo_name,
            filepath="src/base_moved.py",
            content='print("base moved")\n',
            message="Move main ahead of the PR branch",
        )
        head_before = agent.op("gitea_read", "RepoGetBranch",
            owner=self.owner, repo=self.repo_name, branch="feature/pr-test-2",
        )["commit"]["id"]
        agent.op("gitea_execute", "RepoUpdatePullRequest",
            owner=self.owner, repo=self.repo_name,
            index=pr_idx,
        )
        head_after = agent.op("gitea_read", "RepoGetBranch",
            owner=self.owner, repo=self.repo_name, branch="feature/pr-test-2",
        )["commit"]["id"]
        assert head_after != head_before

    def test_241_pr_review_extended(self, agent):
        """Agent tests submit/dismiss/delete review and review comments."""
        pr_idx = TestAgentWorkflow._pr2_index

        # Omitting `event` leaves the review PENDING, which is the only state
        # submit_pull_review accepts (it 422s on anything already submitted).
        review = agent.op("gitea_write", "RepoCreatePullReview",
            owner=self.owner, repo=self.repo_name,
            index=pr_idx,
            body="Review for testing",
        )
        review_id = review["id"]
        assert review["state"] == "PENDING"

        comments = agent.op("gitea_read", "RepoGetPullReviewComments",
            owner=self.owner, repo=self.repo_name,
            index=pr_idx,
            id=review_id,
        )
        assert comments == []

        submitted = agent.op("gitea_write", "RepoSubmitPullReview",
            owner=self.owner, repo=self.repo_name,
            index=pr_idx,
            id=review_id,
            body="Submitted",
            event="COMMENT",
        )
        assert submitted["state"] == "COMMENT"

        # Only APPROVED / REQUEST_CHANGES reviews are dismissible, and Gitea
        # refuses both on your own PR — so 403 is the reachable contract here.
        with gitea_error(403):
            agent.op("gitea_write", "RepoDismissPullReview",
                owner=self.owner, repo=self.repo_name,
                index=pr_idx,
                id=review_id,
                message="Dismissing for test",
            )

        agent.op("gitea_delete", "RepoDeletePullReview",
            owner=self.owner, repo=self.repo_name,
            index=pr_idx,
            id=review_id,
        )
        assert review_id not in [
            r["id"] for r in agent.op("gitea_read", "RepoListPullReviews",
                owner=self.owner, repo=self.repo_name, index=pr_idx,
            )
        ]

    def test_242_cleanup_pr2(self, agent):
        """Clean up PR2 by merging it."""
        pr_idx = TestAgentWorkflow._pr2_index
        deadline = time.monotonic() + 30.0
        while True:
            wait_for_pr_mergeable(agent, self.owner, self.repo_name, pr_idx)
            result = agent.outcome("gitea_execute", "RepoMergePullRequest",
                owner=self.owner, repo=self.repo_name,
                index=pr_idx,
                do="merge",
                delete_branch_after_merge=True,
            )
            if not result.is_error:
                break
            # A delayed branch-update hook can restart the check after the GET.
            error = result.content[0].text
            assert "API 405 " in error and "Please try again later" in error, error
            assert time.monotonic() < deadline, error
            time.sleep(0.1)
        pr = agent.op("gitea_read", "RepoGetPullRequest",
            owner=self.owner, repo=self.repo_name, index=pr_idx,
        )
        assert pr["merged"] is True

    # ── 35. Releases & Tags extended ──────────────────────────

    def test_250_list_releases(self, agent):
        """Agent lists releases."""
        result = agent.op("gitea_read", "RepoListReleases",
            owner=self.owner, repo=self.repo_name,
        )
        assert isinstance(result, list)

    def test_251_delete_release(self, agent):
        """Agent deletes a release."""
        agent.op("gitea_delete", "RepoDeleteRelease",
            owner=self.owner, repo=self.repo_name,
            id=self.release_id,
        )
        with gitea_error(404):
            agent.op("gitea_read", "RepoGetRelease",
                owner=self.owner, repo=self.repo_name,
                id=self.release_id,
            )

    def test_252_delete_tag(self, agent):
        """Agent deletes a tag."""
        agent.op("gitea_delete", "RepoDeleteTag",
            owner=self.owner, repo=self.repo_name,
            tag=self.tag_name,
        )
        assert self.tag_name not in [
            t["name"] for t in agent.op("gitea_read", "RepoListTags",
                owner=self.owner, repo=self.repo_name,
            )
        ]

    # ── 36. Edit tag protection ───────────────────────────────

    def test_253_edit_tag_protection(self, agent):
        """Agent edits tag protection."""
        tp = agent.op("gitea_admin_write", "RepoCreateTagProtection",
            owner=self.owner, repo=self.repo_name,
            name_pattern="release-*",
            whitelist_usernames=[ADMIN_USER],
        )
        tp_id = tp["id"]
        edited = agent.op("gitea_admin_write", "RepoEditTagProtection",
            owner=self.owner, repo=self.repo_name,
            id=tp_id,
            name_pattern="release-v*",
        )
        assert edited["name_pattern"] == "release-v*"
        agent.op("gitea_admin_write", "RepoDeleteTagProtection",
            owner=self.owner, repo=self.repo_name,
            id=tp_id,
        )

    # ── 37. Webhooks extended ─────────────────────────────────

    def test_260_edit_repo_webhook(self, agent):
        """Agent edits a repo webhook."""
        hook = agent.op("gitea_admin_write", "CreateRepoWebhook",
            owner=self.owner, repo=self.repo_name,
            config={"url": "https://httpbin.org/post", "content_type": "json"},
            events=["push"],
        )
        hook_id = hook["id"]
        result = agent.op("gitea_admin_write", "RepoEditHook",
            owner=self.owner, repo=self.repo_name,
            id=hook_id,
            events=["push", "issues"],
            branch_filter="",
            authorization_header="",
        )
        # Gitea expands 'issues' into its issue_* sub-events.
        assert {"push", "issues"} <= set(result["events"])

        # Only queues the delivery, so an unreachable target URL is still 'ok'.
        agent.op("gitea_execute", "RepoTestHook",
            owner=self.owner, repo=self.repo_name,
            id=hook_id,
        )

        agent.op("gitea_admin_write", "RepoDeleteHook",
            owner=self.owner, repo=self.repo_name,
            id=hook_id,
        )

    def test_261_edit_org_webhook(self, agent):
        """Agent edits an org webhook."""
        hook = agent.op("gitea_admin_write", "CreateOrgWebhook",
            org=self.org_name,
            config={"url": "https://httpbin.org/post", "content_type": "json"},
            events=["push"],
        )
        hook_id = hook["id"]
        result = agent.op("gitea_admin_write", "OrgEditHook",
            org=self.org_name,
            id=hook_id,
            events=["push", "repository"],
            branch_filter="",
            authorization_header="",
        )
        assert sorted(result["events"]) == ["push", "repository"]
        agent.op("gitea_admin_write", "OrgDeleteHook", org=self.org_name, id=hook_id)

    # ── 38. Deploy keys ───────────────────────────────────────

    def test_270_deploy_keys(self, agent, ssh_pubkey):
        """Agent manages deploy keys."""
        pub_key = ssh_pubkey

        result = agent.op("gitea_admin_write", "CreateDeployKey",
            owner=self.owner, repo=self.repo_name,
            title="test-deploy-key",
            key=pub_key,
            read_only=True,
        )
        key_id = result["id"]

        fetched = agent.op("gitea_read", "RepoGetKey",
            owner=self.owner, repo=self.repo_name,
            id=key_id,
        )
        assert fetched["title"] == "test-deploy-key"

        keys = agent.op("gitea_read", "RepoListKeys",
            owner=self.owner, repo=self.repo_name,
        )
        assert isinstance(keys, list)

        agent.op("gitea_admin_write", "RepoDeleteKey",
            owner=self.owner, repo=self.repo_name,
            id=key_id,
        )

    # ── 39. SSH keys ──────────────────────────────────────────

    def test_271_ssh_keys(self, agent, ssh_pubkey):
        """Agent manages user SSH keys."""
        pub_key = ssh_pubkey

        result = agent.op("gitea_admin_write", "UserCurrentPostKey",
            title="test-ssh-key",
            key=pub_key,
        )
        key_id = result["id"]

        keys = agent.op("gitea_read", "UserCurrentListKeys")
        assert isinstance(keys, list)

        agent.op("gitea_admin_write", "UserCurrentDeleteKey", id=key_id)

    # ── 40. GPG keys ─────────────────────────────────────────

    def test_272_gpg_keys(self, agent):
        """Agent lists GPG keys and gets rejected on a malformed one."""
        assert agent.op("gitea_read", "UserCurrentListGPGKeys") == []

        with gitea_error(422):
            agent.op("gitea_admin_write", "UserCurrentPostGPGKey",
                armored_public_key="not-a-real-key",
            )

        # Gitea's GPG delete is idempotent — unknown ids answer 204, not 404.
        agent.op("gitea_admin_write", "UserCurrentDeleteGPGKey", id=999999)

    # ── 41. Wiki extended ─────────────────────────────────────

    def test_280_delete_wiki_page(self, agent):
        """Agent deletes a wiki page."""
        # Create a page to delete
        agent.op("gitea_write", "RepoCreateWikiPage",
            owner=self.owner, repo=self.repo_name,
            title="PageToDelete",
            content="This page will be deleted.\n",
            message="Create page to delete",
        )
        agent.op("gitea_delete", "RepoDeleteWikiPage",
            owner=self.owner, repo=self.repo_name,
            pageName="PageToDelete",
        )

    # ── 42. File ops extended ─────────────────────────────────

    def test_290_delete_file(self, agent):
        """Agent deletes a file."""
        # Create a file to delete
        agent.op("gitea_write", "RepoCreateFile",
            owner=self.owner, repo=self.repo_name,
            filepath="temp_delete_me.txt",
            content="Delete me\n",
            message="Add temp file",
        )
        file_info = agent.op("gitea_read", "RepoGetContents",
            owner=self.owner, repo=self.repo_name,
            filepath="temp_delete_me.txt",
        )
        agent.op("gitea_delete", "RepoDeleteFile",
            owner=self.owner, repo=self.repo_name,
            filepath="temp_delete_me.txt",
            message="Delete temp file",
            sha=file_info["sha"],
        )

    def test_291_delete_branch(self, agent):
        """Agent deletes a branch."""
        agent.op("gitea_write", "RepoCreateBranch",
            owner=self.owner, repo=self.repo_name,
            new_branch_name="branch-to-delete",
            old_ref_name="main",
        )
        agent.op("gitea_delete", "RepoDeleteBranch",
            owner=self.owner, repo=self.repo_name,
            branch="branch-to-delete",
        )

    # ── 43. Notifications extended ────────────────────────────

    def test_300_mark_notifications_read(self, agent):
        """Agent marks notifications as read — nothing to mark, so no threads
        come back (Gitea never notifies the user who acted)."""
        assert agent.op("gitea_write", "NotifyReadList") == []

    def test_301_mark_repo_notifications_read(self, agent):
        """Agent marks repo notifications as read."""
        assert agent.op("gitea_write", "NotifyReadRepoList",
            owner=self.owner, repo=self.repo_name,
        ) == []

    def test_302_notification_thread(self, agent):
        """Agent reads notification threads."""
        # Single-actor instance: the only actor is the one who caused every
        # event, and Gitea skips the doer, so the inbox stays empty.
        assert agent.op("gitea_read", "NotifyGetList") == []

        with gitea_error(404):
            agent.op("gitea_read", "NotifyGetThread", id=999999)
        with gitea_error(404):
            agent.op("gitea_write", "NotifyReadThread", id=999999)

    # ── 44. User mgmt extended ────────────────────────────────

    def test_310_follow_unfollow(self, agent):
        """Agent follows and unfollows a user."""
        agent.op("gitea_write", "UserCurrentPutFollow", username="testuser2")
        agent.op("gitea_read", "UserCheckFollowing",
            username=ADMIN_USER, target="testuser2",
        )
        agent.op("gitea_delete", "UserCurrentDeleteFollow", username="testuser2")
        with gitea_error(404):
            agent.op("gitea_read", "UserCheckFollowing",
                username=ADMIN_USER, target="testuser2",
            )

    def test_311_block_unblock(self, agent):
        """Agent blocks and unblocks a user."""
        agent.op("gitea_admin_write", "UserBlockUser", username="testuser2")
        agent.op("gitea_admin_write", "UserUnblockUser", username="testuser2")

    def test_312_list_user_heatmap(self, agent):
        """Agent lists user heatmap."""
        result = agent.op("gitea_read", "UserGetHeatmapData", username=ADMIN_USER)
        assert isinstance(result, list)

    def test_313_update_user_settings(self, agent):
        """Agent updates user settings."""
        result = agent.op("gitea_write", "UpdateUserSettings",
            full_name="Test Admin Updated",
            language="en-US",
        )
        assert result["full_name"] == "Test Admin Updated"
        assert result["language"] == "en-US"

    def test_314_add_delete_user_email(self, agent):
        """Agent adds and deletes a user email."""
        added = agent.op("gitea_write", "UserAddEmail",
            emails=["extra@test.local"],
        )
        assert "extra@test.local" in [e["email"] for e in added]

        agent.op("gitea_delete", "UserDeleteEmail",
            emails=["extra@test.local"],
        )
        assert "extra@test.local" not in [
            e["email"] for e in agent.op("gitea_read", "UserListEmails")
        ]

    def test_315_list_followers_following(self, agent):
        """Agent lists followers and following."""
        followers = agent.op("gitea_read", "UserListFollowers", username=ADMIN_USER)
        assert isinstance(followers, list)
        following = agent.op("gitea_read", "UserListFollowing", username=ADMIN_USER)
        assert isinstance(following, list)

    def test_316_list_user_orgs(self, agent):
        """Agent lists user's organizations."""
        result = agent.op("gitea_read", "OrgListUserOrgs", username=ADMIN_USER)
        assert isinstance(result, list)

    # ── 45. User actions secrets/variables ────────────────────

    def test_320_user_action_variables(self, agent):
        """Agent manages user-level action variables."""
        agent.op("gitea_write", "CreateUserVariable",
            variablename="USER_TEST_VAR",
            value="user_value",
        )
        var = agent.op("gitea_read", "GetUserVariable",
            variablename="USER_TEST_VAR",
        )
        assert var["data"] == "user_value"

        agent.op("gitea_write", "UpdateUserVariable",
            variablename="USER_TEST_VAR",
            value="updated_user_value",
            description="",
        )
        assert agent.op("gitea_read", "GetUserVariable",
            variablename="USER_TEST_VAR",
        )["data"] == "updated_user_value"

        variables = agent.op("gitea_read", "GetUserVariablesList")
        assert [v["name"] for v in variables] == ["USER_TEST_VAR"]

        agent.op("gitea_delete", "DeleteUserVariable",
            variablename="USER_TEST_VAR",
        )
        assert agent.op("gitea_read", "GetUserVariablesList") == []

    def test_321_user_action_secrets(self, agent):
        """Agent manages user-level action secrets.

        Create/delete only — Gitea exposes a list endpoint for org and repo
        secrets but none for user secrets, so there is no op to call."""
        agent.op("gitea_write", "UpdateUserSecret",
            secretname="USER_SECRET",
            data="secret_data",
            description="",
        )
        agent.op("gitea_delete", "DeleteUserSecret",
            secretname="USER_SECRET",
        )

    # ── 46. Org extended ──────────────────────────────────────

    def test_330_org_repos(self, agent):
        """Agent creates and lists org repos."""
        result = agent.op("gitea_write", "CreateOrgRepo",
            org=self.org_name,
            name="org-test-repo",
            description="Org test repo",
            auto_init=True,
        )
        assert result["name"] == "org-test-repo"

        repos = agent.op("gitea_read", "OrgListRepos", org=self.org_name)
        assert isinstance(repos, list)
        assert any("org-test-repo" in r.get("full_name", r.get("name", "")) for r in repos)

        # Same op that 405s on a user-owned repo in test_183.
        teams = agent.op("gitea_read", "RepoListTeams",
            owner=self.org_name, repo="org-test-repo",
        )
        assert [t["name"] for t in teams] == ["Owners"]

    def test_331_org_public_member_ops(self, agent):
        """Agent manages org public membership."""
        agent.op("gitea_write", "OrgPublicizeMember",
            org=self.org_name, username=ADMIN_USER,
        )
        agent.op("gitea_read", "OrgIsPublicMember",
            org=self.org_name, username=ADMIN_USER,
        )
        agent.op("gitea_delete", "OrgConcealMember",
            org=self.org_name, username=ADMIN_USER,
        )
        with gitea_error(404):
            agent.op("gitea_read", "OrgIsPublicMember",
                org=self.org_name, username=ADMIN_USER,
            )

    # ── 47. Teams extended ────────────────────────────────────

    def test_340_edit_team(self, agent):
        """Agent edits a team."""
        result = agent.op("gitea_admin_write", "OrgEditTeam",
            id=self.team_id,
            name="developers",
            description="Updated team description",
        )
        assert result["description"] == "Updated team description"

    def test_341_team_repos(self, agent):
        """Agent manages team repos."""
        agent.op("gitea_admin_write", "OrgAddTeamRepository",
            id=self.team_id,
            org=self.org_name,
            repo="org-test-repo",
        )
        repos = agent.op("gitea_read", "OrgListTeamRepos", id=self.team_id)
        assert [r["full_name"] for r in repos] == [f"{self.org_name}/org-test-repo"]

        checked = agent.op("gitea_read", "OrgListTeamRepo",
            id=self.team_id,
            org=self.org_name,
            repo="org-test-repo",
        )
        assert checked["full_name"] == f"{self.org_name}/org-test-repo"

        agent.op("gitea_admin_write", "OrgRemoveTeamRepository",
            id=self.team_id,
            org=self.org_name,
            repo="org-test-repo",
        )
        assert agent.op("gitea_read", "OrgListTeamRepos", id=self.team_id) == []

    def test_342_remove_team_member(self, agent):
        """Agent removes a team member."""
        agent.op("gitea_admin_write", "OrgRemoveTeamMember",
            id=self.team_id,
            username=ADMIN_USER,
        )
        assert agent.op("gitea_read", "OrgListTeamMembers", id=self.team_id) == []

    # ── 48. Admin extended ────────────────────────────────────

    def test_350_admin_list_orgs(self, agent):
        """Agent lists all orgs (admin)."""
        result = agent.op("gitea_admin_read", "AdminGetAllOrgs")
        assert isinstance(result, list)

    def test_351_admin_create_org(self, agent):
        """Agent creates an org via admin API.

        `username` is the new org's login, `owner_name` the existing user that
        will own it — the path segment is the owner, not the org."""
        result = agent.op("gitea_admin_write", "AdminCreateOrg",
            body_username="admin-created-org",
            username=ADMIN_USER,
            full_name="Admin Created Org",
            visibility="public",
        )
        assert result["username"] == "admin-created-org"
        agent.op("gitea_delete", "OrgDelete", org="admin-created-org")

    def test_352_admin_create_repo_for_user(self, agent):
        """Agent creates a repo for another user (admin)."""
        result = agent.op("gitea_admin_write", "AdminCreateRepo",
            username="testuser2",
            name="admin-created-repo",
            description="Created by admin",
            auto_init=True,
        )
        assert result["name"] == "admin-created-repo"
        assert result["owner"]["login"] == "testuser2"
        agent.op("gitea_delete", "RepoDelete", owner="testuser2", repo="admin-created-repo")

    def test_353_admin_rename_user(self, agent):
        """Agent renames a user (admin)."""
        agent.op("gitea_admin_write", "AdminCreateUser",
            username="temprename",
            email="temprename@test.local",
            password="testuser1234",
            must_change_password=False,
        )
        agent.op("gitea_admin_write", "AdminRenameUser",
            username="temprename",
            new_username="temprenamed",
        )
        assert agent.op("gitea_read", "UserGet", username="temprenamed")["login"] == "temprenamed"
        agent.op("gitea_admin_write", "AdminDeleteUser", username="temprenamed", purge=True)

    def test_354_admin_user_public_keys(self, agent, ssh_pubkey):
        """Agent manages user public keys via admin API."""
        result = agent.op("gitea_admin_write", "AdminCreatePublicKey",
            username="testuser2",
            title="admin-test-key",
            key=ssh_pubkey,
        )
        assert result["title"] == "admin-test-key"
        agent.op("gitea_admin_write", "AdminDeleteUserPublicKey",
            username="testuser2",
            id=result["id"],
        )

    def test_355_admin_unadopted_repos(self, agent):
        """Agent lists two planted unadopted repos, adopts one and deletes the other (admin)."""
        assert agent.op("gitea_admin_read", "AdminUnadoptedList") == []
        adopt, discard = "unadopted-keep", "unadopted-drop"
        with ExitStack() as cleanup:
            for name in (adopt, discard):
                plant_bare_repo(ADMIN_USER, name)
                cleanup.callback(_remove_planted, agent, name)

            assert sorted(agent.op("gitea_admin_read", "AdminUnadoptedList")) == [
                f"{ADMIN_USER}/{discard}", f"{ADMIN_USER}/{adopt}",
            ]
            assert agent.op("gitea_admin_read", "AdminUnadoptedList",
                query=f"{ADMIN_USER}/*-keep",
            ) == [f"{ADMIN_USER}/{adopt}"]

            _ok(agent, "gitea_admin_write", "AdminAdoptRepository", owner=ADMIN_USER, repo=adopt)
            assert agent.op("gitea_read", "RepoGet", owner=ADMIN_USER, repo=adopt)["name"] == adopt
            _ok(agent, "gitea_admin_write", "AdminDeleteUnadoptedRepository", owner=ADMIN_USER, repo=discard)
            assert agent.op("gitea_admin_read", "AdminUnadoptedList") == []

        with gitea_error(404):
            agent.op("gitea_admin_write", "AdminAdoptRepository",
                owner=ADMIN_USER, repo="nonexistent-repo",
            )
        with gitea_error(404):
            agent.op("gitea_admin_write", "AdminDeleteUnadoptedRepository",
                owner=ADMIN_USER, repo="nonexistent-repo",
            )

    def test_356_admin_run_cron_job(self, agent):
        """Agent runs a cron job (admin)."""
        crons = agent.op("gitea_admin_read", "AdminCronList")
        assert "update_mirrors" in [c["name"] for c in crons]
        agent.op("gitea_admin_write", "AdminCronRun", task=crons[0]["name"])

    def test_357_admin_search_emails(self, agent):
        """Agent searches emails (admin)."""
        result = agent.op("gitea_admin_read", "AdminSearchEmails", q="test")
        assert isinstance(result, list)

    # ── 49. Milestones cleanup (delete) ───────────────────────

    def test_360_delete_milestone(self, agent):
        """Agent deletes a milestone."""
        agent.op("gitea_delete", "IssueDeleteMilestone",
            owner=self.owner, repo=self.repo_name,
            id=str(self.milestone_id),
        )
        assert agent.op("gitea_read", "IssueGetMilestonesList",
            owner=self.owner, repo=self.repo_name, state="all",
        ) == []

    def test_361_delete_repo_label(self, agent):
        """Agent deletes a repo label."""
        agent.op("gitea_delete", "IssueDeleteLabel",
            owner=self.owner, repo=self.repo_name,
            id=self.label_id,
        )
        assert agent.op("gitea_read", "IssueListLabels",
            owner=self.owner, repo=self.repo_name,
        ) == []

    # ── 50. Packages ──────────────────────────────────────────

    def test_370_packages(self, agent):
        """Agent reads and deletes a package.

        The upload API lives outside /api/v1 and has no MCP op, so the package
        is published over raw HTTP first (see conftest)."""
        upload_generic_package("agent-pkg", "1.0.0", "hello.txt", b"hello")

        packages = agent.op("gitea_read", "ListPackages", owner=self.owner)
        assert [p["name"] for p in packages] == ["agent-pkg"]

        pkg = agent.op("gitea_read", "GetPackage",
            owner=self.owner, type="generic", name="agent-pkg", version="1.0.0",
        )
        assert pkg["version"] == "1.0.0"

        files = agent.op("gitea_read", "ListPackageFiles",
            owner=self.owner, type="generic", name="agent-pkg", version="1.0.0",
        )
        assert [f["name"] for f in files] == ["hello.txt"]

        versions = agent.op("gitea_read", "ListPackageVersions",
            owner=self.owner, type="generic", name="agent-pkg",
        )
        assert [v["version"] for v in versions] == ["1.0.0"]

        agent.op("gitea_delete", "DeletePackageVersion",
            owner=self.owner, type="generic", name="agent-pkg", version="1.0.0",
        )
        with gitea_error(404):
            agent.op("gitea_read", "GetPackage",
                owner=self.owner, type="generic", name="agent-pkg", version="1.0.0",
            )

    def test_371_admin_package_filters(self, agent):
        """Agent filters package versions and observes a deletion in the admin list."""
        for name in ("agent-filter-match", "agent-filter-other"):
            upload_generic_package(name, "1.0.0", "payload.txt", b"filter fixture")
        packages = agent.op("gitea_admin_read", "AdminListPackages", type="generic", q="agent-filter")
        assert {(p["name"], p["version"]) for p in packages} == {
            ("agent-filter-match", "1.0.0"), ("agent-filter-other", "1.0.0"),
        }
        assert [p["name"] for p in agent.op("gitea_admin_read", "AdminListPackages", q="filter-match")] == ["agent-filter-match"]
        assert agent.op("gitea_admin_read", "AdminListPackages", type="npm", q="agent-filter") == []
        agent.op("gitea_delete", "DeletePackageVersion",
            owner=self.owner, type="generic", name="agent-filter-match", version="1.0.0",
        )
        assert agent.op("gitea_admin_read", "AdminListPackages", q="filter-match") == []
        assert [p["name"] for p in agent.op("gitea_admin_read", "AdminListPackages", type="generic", q="agent-filter")] == ["agent-filter-other"]
        agent.op("gitea_delete", "DeletePackageVersion",
            owner=self.owner, type="generic", name="agent-filter-other", version="1.0.0",
        )
        assert agent.op("gitea_admin_read", "AdminListPackages", q="agent-filter") == []

    def test_372_deploy_token_lifecycle(self, agent):
        """Agent creates scoped credentials, reads only metadata back, and revokes them."""
        for read_only in (True, False):
            token = agent.op("gitea_admin_write", "CreateDeployToken",
                owner=self.owner, repo=self.repo_name,
                title=f"integration-token-{read_only}", read_only=read_only,
            )
            assert token["token"].startswith("gdt_")
            key_id = token["id"]
            saved = agent.op("gitea_read", "RepoGetKey", owner=self.owner, repo=self.repo_name, id=key_id)
            assert saved["key_type"] == "token"
            assert saved["read_only"] is read_only
            assert saved["fingerprint"] == token["fingerprint"]
            assert not saved.get("token")
            listed = next(k for k in agent.op("gitea_read", "RepoListKeys", owner=self.owner, repo=self.repo_name) if k["id"] == key_id)
            assert listed["read_only"] is read_only
            assert not listed.get("token")
            agent.op("gitea_admin_write", "RepoDeleteKey", owner=self.owner, repo=self.repo_name, id=key_id)
            assert key_id not in [k["id"] for k in agent.op("gitea_read", "RepoListKeys", owner=self.owner, repo=self.repo_name)]
            with gitea_error(404):
                agent.op("gitea_read", "RepoGetKey", owner=self.owner, repo=self.repo_name, id=key_id)

    # ── 51. Workflows/CI extended ─────────────────────────────

    def test_380_workflow_ops(self, agent):
        """Agent reads the workflow, the run dispatched in test_113, and its job."""
        workflow = agent.op("gitea_read", "ActionsGetWorkflow",
            owner=self.owner, repo=self.repo_name,
            workflow_id="test.yml",
        )
        assert workflow["path"] == ".gitea/workflows/test.yml"
        assert workflow["state"] == "active"

        run_id = TestAgentWorkflow.workflow_run_id
        run = agent.op("gitea_read", "GetWorkflowRun",
            owner=self.owner, repo=self.repo_name, run=run_id,
        )
        assert run["id"] == run_id

        jobs = agent.op("gitea_read", "ListWorkflowRunJobs",
            owner=self.owner, repo=self.repo_name, run=run_id,
        )
        assert [j["name"] for j in jobs] == ["test"]
        job_id = jobs[0]["id"]

        job = agent.op("gitea_read", "GetWorkflowJob",
            owner=self.owner, repo=self.repo_name, job_id=job_id,
        )
        assert job["id"] == job_id
        assert job["run_id"] == run_id

        # Logs only exist once a runner picks the job up; none is registered.
        with gitea_error(404):
            agent.text("gitea_read", "GetWorkflowJobLogs",
                owner=self.owner, repo=self.repo_name, job_id=job_id,
            )
        with gitea_error(404):
            agent.op("gitea_read", "GetWorkflowRunLogs",
                owner=self.owner, repo=self.repo_name, run_id=run_id,
            )

    def _dispatch_and_wait(self, agent) -> dict:
        """Dispatch test.yml and return the run it queues - newer than every run seen before."""
        seen = {r["id"] for r in agent.op("gitea_read", "GetWorkflowRuns",
            owner=self.owner, repo=self.repo_name,
        )["items"]}
        agent.op("gitea_execute", "ActionsDispatchWorkflow",
            owner=self.owner, repo=self.repo_name,
            workflow_id="test.yml", ref="main", inputs={"greeting": "cancel me"},
        )
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            fresh = [r for r in agent.op("gitea_read", "GetWorkflowRuns",
                owner=self.owner, repo=self.repo_name,
            )["items"] if r["id"] not in seen]
            if fresh:
                return fresh[0]
            time.sleep(0.5)
        raise AssertionError("the dispatched run did not appear within 20s")

    def test_381_cancel_and_approve_workflow_runs(self, agent):
        """Agent cancels and force-cancels queued runs (no runner picks them up), then hits the 409s."""
        run = self._dispatch_and_wait(agent)
        assert run["status"] == "queued"
        cancelled = agent.op("gitea_execute", "CancelWorkflowRun",
            owner=self.owner, repo=self.repo_name, run=run["id"],
        )
        assert (cancelled["id"], cancelled["status"], cancelled["conclusion"]) == (
            run["id"], "completed", "cancelled",
        )
        jobs = agent.op("gitea_read", "ListWorkflowRunJobs",
            owner=self.owner, repo=self.repo_name, run=run["id"],
        )
        assert [(j["status"], j["conclusion"]) for j in jobs] == [("completed", "cancelled")]

        forced = self._dispatch_and_wait(agent)
        result = agent.op("gitea_execute", "ForceCancelWorkflowRun",
            owner=self.owner, repo=self.repo_name, run=forced["id"],
        )
        assert (result["status"], result["conclusion"]) == ("completed", "cancelled")

        for op in ("CancelWorkflowRun", "ForceCancelWorkflowRun", "ApproveWorkflowRun"):
            with gitea_error(409):
                agent.op("gitea_execute", op, owner=self.owner, repo=self.repo_name, run=run["id"])

    # ── 52. Runners ───────────────────────────────────────────

    # No act_runner is registered in the test instance, so every scope lists
    # zero runners and get/delete of a runner id can only answer 404.

    def test_390_repo_runners(self, agent):
        """Agent lists repo runners and creates registration token."""
        result = agent.op("gitea_read", "GetRepoRunners",
            owner=self.owner, repo=self.repo_name,
        )
        assert result == []

        token = agent.op("gitea_admin_write", "RepoCreateRunnerRegistrationToken",
            owner=self.owner, repo=self.repo_name,
        )
        assert token["token"]

        with gitea_error(404):
            agent.op("gitea_read", "GetRepoRunner",
                owner=self.owner, repo=self.repo_name, runner_id=99999,
            )
        with gitea_error(404):
            agent.op("gitea_admin_write", "DeleteRepoRunner",
                owner=self.owner, repo=self.repo_name, runner_id=99999,
            )

    def test_391_org_runners(self, agent):
        """Agent lists org runners and creates registration token."""
        assert agent.op("gitea_read", "GetOrgRunners", org=self.org_name) == []
        assert agent.op("gitea_admin_write", "OrgCreateRunnerRegistrationToken", org=self.org_name)["token"]

        with gitea_error(404):
            agent.op("gitea_read", "GetOrgRunner", org=self.org_name, runner_id=99999)
        with gitea_error(404):
            agent.op("gitea_admin_write", "DeleteOrgRunner", org=self.org_name, runner_id=99999)

    def test_392_user_runners(self, agent):
        """Agent lists user runners and creates registration token."""
        assert agent.op("gitea_read", "GetUserRunners") == []
        assert agent.op("gitea_admin_write", "UserCreateRunnerRegistrationToken")["token"]

        with gitea_error(404):
            agent.op("gitea_read", "GetUserRunner", runner_id=99999)
        with gitea_error(404):
            agent.op("gitea_admin_write", "DeleteUserRunner", runner_id=99999)

    def test_393_admin_runners(self, agent):
        """Agent lists admin runners and creates registration token."""
        assert agent.op("gitea_admin_read", "GetAdminRunners") == []
        assert agent.op("gitea_admin_write", "AdminCreateRunnerRegistrationToken")["token"]

        with gitea_error(404):
            agent.op("gitea_admin_read", "GetAdminRunner", runner_id=99999)
        with gitea_error(404):
            agent.op("gitea_admin_write", "DeleteAdminRunner", runner_id=99999)

    @pytest.mark.parametrize("scope", ["repo", "org", "my"])
    def test_393_project_lifecycle(self, agent, scope):
        """Agent manages boards and verifies persisted state in every owner scope."""
        prefix = {"repo": "Repo", "org": "Org", "my": "UserCurrent"}[scope]
        owner = self.org_name if scope == "org" else self.owner
        repo = "org-test-repo" if scope == "org" else self.repo_name
        scope_params = {
            "repo": {"owner": owner, "repo": repo},
            "org": {"org": owner},
            "my": {},
        }[scope]
        project = agent.op("gitea_write", f"{prefix}CreateProject", **scope_params,
            title="Lifecycle board", description="Initial description",
            card_type="images_and_text", template_type="none",
        )
        project_id = project["id"]
        params = {**scope_params, "id": project_id}
        saved = agent.op("gitea_read", f"{prefix}GetProject", **params)
        assert saved["title"] == "Lifecycle board"
        assert saved["description"] == "Initial description"
        assert saved["card_type"] == "images_and_text"
        assert saved["template_type"] == "none"
        assert saved["state"] == "open"
        assert project_id in [p["id"] for p in agent.op("gitea_read", f"{prefix}ListProjects", **scope_params)]
        if scope != "repo":
            assert project_id in [p["id"] for p in agent.op("gitea_read", "UserListProjects", username=owner)]

        agent.op("gitea_write", f"{prefix}EditProject", **params,
            title="Renamed board", description="", card_type="text_only",
        )
        saved = agent.op("gitea_read", f"{prefix}GetProject", **params)
        assert saved["title"] == "Renamed board"
        assert saved["description"] == ""
        assert saved["card_type"] == "text_only"

        todo = agent.op("gitea_write", f"{prefix}CreateProjectColumn", **params,
            title="To do", color="#FF0000",
        )["id"]
        done = agent.op("gitea_write", f"{prefix}CreateProjectColumn", **params, title="Done")["id"]
        disposable = agent.op("gitea_write", f"{prefix}CreateProjectColumn", **params, title="Temporary")["id"]
        agent.op("gitea_write", f"{prefix}EditProjectColumn", **params, column_id=todo, sorting=7)
        assert agent.op("gitea_read", f"{prefix}GetProjectColumn", **params, column_id=todo)["sorting"] == 7
        agent.op("gitea_write", f"{prefix}EditProjectColumn", **params,
            column_id=todo, title="Queued", color="", sorting=0,
        )
        column = agent.op("gitea_read", f"{prefix}GetProjectColumn", **params, column_id=todo)
        assert column["title"] == "Queued"
        assert column.get("color", "") == ""
        assert column["sorting"] == 0

        agent.op("gitea_write", f"{prefix}MoveProjectColumns", **params, column_ids=[done, todo, disposable])
        columns = agent.op("gitea_read", f"{prefix}ListProjectColumns", **params)
        assert [c["id"] for c in columns] == [done, todo, disposable]
        assert [c["sorting"] for c in columns] == [0, 1, 2]
        with gitea_error(422):
            agent.op("gitea_write", f"{prefix}MoveProjectColumns", **params, column_ids=[todo])
        assert [c["id"] for c in agent.op("gitea_read", f"{prefix}ListProjectColumns", **params)] == [done, todo, disposable]
        agent.op("gitea_write", f"{prefix}SetDefaultProjectColumn", **params, column_id=done)
        assert [c["id"] for c in agent.op("gitea_read", f"{prefix}ListProjectColumns", **params) if c["default"]] == [done]

        issue = agent.op("gitea_write", "CreateIssue", owner=owner, repo=repo,
            title=f"{scope} board issue", body="<brief>Project placement fixture</brief>",
        )
        issue_id = agent.op("gitea_read", "IssueGetIssue", owner=owner, repo=repo, index=issue["number"])["id"]
        assert issue_id != issue["number"]
        agent.op("gitea_write", f"{prefix}AddIssueToProjectColumn", **params, column_id=todo, issue_id=issue_id)
        assert [i["id"] for i in agent.op("gitea_read", f"{prefix}ListProjectColumnIssues", **params, column_id=todo)] == [issue_id]
        assert agent.op("gitea_read", f"{prefix}GetProject", **params)["num_issues"] == 1
        foreign_owner = self.owner if scope == "org" else self.org_name
        foreign_repo = self.repo_name if scope == "org" else "org-test-repo"
        foreign_issue = agent.op("gitea_write", "CreateIssue", owner=foreign_owner, repo=foreign_repo,
            title=f"Outside the {scope} project scope",
            body="<brief>Foreign project scope fixture</brief>",
        )
        with gitea_error(404 if scope == "repo" else 403):
            agent.op("gitea_write", f"{prefix}AddIssueToProjectColumn", **params,
                column_id=todo, issue_id=foreign_issue["id"],
            )
        assert [i["id"] for i in agent.op("gitea_read", f"{prefix}ListProjectColumnIssues", **params, column_id=todo)] == [issue_id]

        agent.op("gitea_write", f"{prefix}MoveProjectIssue", **params, issue_id=issue_id, column_id=done, sorting=0)
        assert agent.op("gitea_read", f"{prefix}ListProjectColumnIssues", **params, column_id=todo) == []
        assert [i["id"] for i in agent.op("gitea_read", f"{prefix}ListProjectColumnIssues", **params, column_id=done)] == [issue_id]
        with gitea_error(404):
            agent.op("gitea_delete", f"{prefix}RemoveIssueFromProjectColumn", **params, column_id=todo, issue_id=issue_id)
        assert agent.op("gitea_read", f"{prefix}GetProject", **params)["num_issues"] == 1

        agent.op("gitea_write", f"{prefix}EditProject", **params, state="closed")
        assert agent.op("gitea_read", f"{prefix}GetProject", **params)["state"] == "closed"
        assert project_id not in [p["id"] for p in agent.op("gitea_read", f"{prefix}ListProjects", **scope_params)]
        assert project_id in [p["id"] for p in agent.op("gitea_read", f"{prefix}ListProjects", **scope_params, state="closed")]
        with gitea_error(403):
            agent.op("gitea_write", f"{prefix}CreateProjectColumn", **params, title="Rejected while closed")
        with gitea_error(403):
            agent.op("gitea_write", f"{prefix}MoveProjectIssue", **params, issue_id=issue_id, column_id=todo)
        assert [c["id"] for c in agent.op("gitea_read", f"{prefix}ListProjectColumns", **params)] == [done, todo, disposable]
        assert [i["id"] for i in agent.op("gitea_read", f"{prefix}ListProjectColumnIssues", **params, column_id=done)] == [issue_id]
        agent.op("gitea_write", f"{prefix}EditProject", **params, state="open")

        agent.op("gitea_delete", f"{prefix}RemoveIssueFromProjectColumn", **params, column_id=done, issue_id=issue_id)
        assert agent.op("gitea_read", f"{prefix}ListProjectColumnIssues", **params, column_id=done) == []
        assert agent.op("gitea_read", f"{prefix}GetProject", **params)["num_issues"] == 0
        agent.op("gitea_delete", f"{prefix}DeleteProjectColumn", **params, column_id=disposable)
        assert [c["id"] for c in agent.op("gitea_read", f"{prefix}ListProjectColumns", **params)] == [done, todo]
        with gitea_error(422):
            agent.op("gitea_delete", f"{prefix}DeleteProjectColumn", **params, column_id=done)
        assert agent.op("gitea_read", f"{prefix}GetProjectColumn", **params, column_id=done)["default"] is True
        agent.op("gitea_delete", f"{prefix}DeleteProject", **params)
        assert project_id not in [p["id"] for p in agent.op("gitea_read", f"{prefix}ListProjects", **scope_params, state="all")]
        with gitea_error(404):
            agent.op("gitea_read", f"{prefix}GetProject", **params)
        assert agent.op("gitea_read", "IssueGetIssue", owner=owner, repo=repo, index=issue["number"])["id"] == issue_id

    # ── 53. Org member removal (before cleanup) ───────────────

    def test_394_remove_org_member(self, agent):
        """Agent removes an org member."""
        # Team membership is what makes testuser2 an org member.
        agent.op("gitea_admin_write", "OrgAddTeamMember",
            id=self.team_id,
            username="testuser2",
        )
        assert "testuser2" in [
            m["login"] for m in agent.op("gitea_read", "OrgListMembers", org=self.org_name)
        ]
        agent.op("gitea_admin_write", "OrgDeleteMember",
            org=self.org_name,
            username="testuser2",
        )
        assert "testuser2" not in [
            m["login"] for m in agent.op("gitea_read", "OrgListMembers", org=self.org_name)
        ]

    # ── 54. Template repo (create from template) ──────────────

    def test_395_create_repo_from_template(self, agent):
        """Agent creates a repo from a template."""
        assert agent.op("gitea_write", "RepoEdit",
            owner=self.owner, repo=self.repo_name,
            template=True,
        )["template"] is True

        # Gitea 422s with "must select at least one template item" unless at
        # least one of git_content/topics/labels is requested.
        result = agent.op("gitea_write", "GenerateRepo",
            template_owner=self.owner,
            template_repo=self.repo_name,
            name="from-template-repo",
            owner=self.owner,
            description="Created from template",
            git_content=True,
        )
        assert result["name"] == "from-template-repo"
        agent.op("gitea_delete", "RepoDelete", owner=self.owner, repo="from-template-repo")

        assert agent.op("gitea_write", "RepoEdit",
            owner=self.owner, repo=self.repo_name,
            template=False,
        )["template"] is False

    # ── 55. Transfer repo ─────────────────────────────────────

    def test_396_transfer_repo(self, agent):
        """Agent transfers a repo."""
        agent.op("gitea_write", "CreateCurrentUserRepo",
            name="repo-to-transfer",
            description="Will be transferred",
            auto_init=True,
        )
        transferred = agent.op("gitea_admin_write", "RepoTransfer",
            owner=self.owner,
            repo="repo-to-transfer",
            new_owner=self.org_name,
        )
        assert transferred["owner"]["login"] == self.org_name
        agent.op("gitea_delete", "RepoDelete", owner=self.org_name, repo="repo-to-transfer")

    # ── 56. Org repo cleanup ──────────────────────────────────

    def test_397_cleanup_org_repo(self, agent):
        """Clean up org-test-repo."""
        agent.op("gitea_delete", "RepoDelete", owner=self.org_name, repo="org-test-repo")

    # ── 30. Cleanup ──────────────────────────────────────────

    def test_900_cleanup_org(self, agent):
        """Agent cleans up the organization."""
        agent.op("gitea_admin_write", "OrgDeleteTeam", id=self.team_id)
        agent.op("gitea_delete", "OrgDelete", org=self.org_name)
        with gitea_error(404):
            agent.op("gitea_read", "OrgGet", org=self.org_name)

    def test_901_cleanup_user(self, agent):
        """Agent cleans up the test user."""
        agent.op("gitea_admin_write", "AdminDeleteUser", username="testuser2", purge=True)
        with gitea_error(404):
            agent.op("gitea_read", "UserGet", username="testuser2")

    def test_999_delete_repo(self, agent):
        """Agent deletes the test repo."""
        agent.op("gitea_delete", "RepoDelete", owner=self.owner, repo=self.repo_name)
        with gitea_error(404):
            agent.op("gitea_read", "RepoGet", owner=self.owner, repo=self.repo_name)

