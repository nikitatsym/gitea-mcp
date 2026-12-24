"""Every operation is in the group of its kind of action, and the descriptions of the groups say so.

What an operation does is told here by its endpoint, not by the table: a new endpoint that manages
access fails until the table puts it where access is managed.
"""

from __future__ import annotations

import re

import pytest
from spec import CODEGEN, TABLE, endpoint_of
from test_swagger_conformance import endpoints_by_hand

from gitea_mcp.core import groups
from gitea_mcp.server import server

# The segments of the paths under which access is managed, and how the descriptions call them.
ACCESS = {
    "token": "tokens", "tokens": "tokens",
    "keys": "keys", "gpg_keys": "keys", "gpg_key_verify": "keys",
    "applications": "OAuth2 applications",
    "collaborators": "collaborators",
    "teams": "teams", "members": "teams",
    "blocks": "blocked users",
    "runners": "CI runners",
    "branch_protections": "branch and tag protection", "tag_protections": "branch and tag protection",
    "hooks": "webhooks",
    "push_mirrors": "push mirrors",
    "transfer": "transfers",
}
README = (CODEGEN.parent / "README.md").read_text("utf-8")

GROUP_OF = {operation.name: operation.group.name for operation in server.operations}
ENDPOINTS = endpoints_by_hand() | {
    name: {(endpoint_of(name).path, endpoint_of(name).method)} for name in TABLE
}
CHANGED_PATH = {
    name: path for name, found in ENDPOINTS.items() for path, method in found if method != "GET"
}


def _in(*names: str) -> set[str]:
    return {operation for operation, group in GROUP_OF.items() if group in names}


def test_access_and_the_instance_are_managed_in_one_group() -> None:
    managing = {
        name
        for name, path in CHANGED_PATH.items()
        if path.startswith("/admin/") or ACCESS.keys() & {*path.split("/")}
    }
    # The test of a webhook only sends once more, and an issue can block another one.
    others = {"RepoTestHook", "AddIssueBlock", "RemoveIssueBlock"}
    # The forced merge goes past the protection of a branch.
    expected = managing - others | {"RepoForceMergePullRequest"}

    assert _in("gitea_admin_write") == expected


def test_what_changes_nothing_is_in_a_group_that_reads() -> None:
    reading = ENDPOINTS.keys() - CHANGED_PATH.keys() - _in("root")
    # These send a text or a list of files, too long for a query, and WorkflowRunsWait polls.
    reading |= {"RenderMarkdown", "RenderMarkdownRaw", "RenderMarkup", "RepoGetFileContentsPost"}

    assert _in("gitea_read", "gitea_admin_read") == reading | {"WorkflowRunsWait"}


def test_actions_and_deletions_are_not_among_the_edits() -> None:
    actions = {"RepoForcePushFiles", "RepoMergePullRequest", "RepoTestHook", "RepoUpdateBranch", "RepoUpdatePullRequest"}

    assert actions <= _in("gitea_execute")
    assert "RepoChangeAndDeleteFiles" in _in("gitea_delete")
    assert {"RepoChangeFiles", "RepoApplyDiffPatch", "RenameOrg"} <= _in("gitea_write")


def _readme_row(group: str) -> str:
    return next(line for line in README.splitlines() if line.startswith(f"| `{group}` |"))


@pytest.mark.parametrize("text", [groups["gitea_admin_write"].doc, _readme_row("gitea_admin_write")], ids=["tool", "README"])
def test_the_group_that_manages_access_names_all_kinds_of_it(text: str) -> None:
    # The paths of git hooks are under those of webhooks.
    assert [kind for kind in {*ACCESS.values(), "git hooks"} if kind not in text] == []


@pytest.mark.parametrize("text", [groups["gitea_read"].doc, _readme_row("gitea_read")], ids=["tool", "README"])
def test_the_group_that_reads_does_not_promise_to_hide_private_repositories(text: str) -> None:
    assert re.search(r"whatever the token .*can see, private repositories too", text)


def test_the_readme_puts_operations_into_their_groups() -> None:
    of_group = {name: re.findall(r"`(\w+)`", _readme_row(name).rsplit("|", 2)[1]) for name in groups}
    apart = dict(re.findall(r"^\|.*\| `(Repo\w+)` \| `(gitea_\w+)` \|$", README, re.MULTILINE))

    assert all(of_group.values())
    told = {operation: group for group, names in of_group.items() for operation in names} | apart
    assert told == {operation: GROUP_OF[operation] for operation in told}
    assert apart.keys() == {"RepoChangeAndDeleteFiles", "RepoForcePushFiles", "RepoForceMergePullRequest"}
