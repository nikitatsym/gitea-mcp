"""Calls that Gitea would answer with success without doing what they say: refused, with what to pass.

test_refusals_on_gitea.py shows on a real Gitea that nothing changes.
"""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest
from conftest import AgentSimulator, agent_session, mock_client
from mcp_plinth import ToolError
from spec import AMENDMENTS, TABLE, endpoint_of, inputs_of, open_inputs

REPO = {"owner": "me", "repo": "proj"}
HOOK = {"id": 1, "events": ["push"], "branch_filter": "", "authorization_header": ""}
NEW_HOOK = {"type": "gitea", "config": {"url": "https://x.test", "content_type": "json"}}
TRACKER = {
    "external_tracker_url": "https://x.test", "external_tracker_format": "",
    "external_tracker_style": "numeric", "external_tracker_regexp_pattern": "",
}
BUILT_IN = dict.fromkeys(
    ("enable_time_tracker", "allow_only_contributors_to_track_time", "enable_issue_dependencies"), True
)
WRITE, EXECUTE, DELETE, ADMIN = "gitea_write", "gitea_execute", "gitea_delete", "gitea_admin_write"
RULE, NEW_RULE = REPO | {"name": "main"}, REPO | {"rule_name": "main"}
# What is on in a branch protection only together with another input.
SWITCHED_BY = {
    "enable_push_whitelist": "enable_push",
    "push_whitelist_deploy_keys": "enable_push_whitelist",
    "enable_force_push_allowlist": "enable_force_push",
    "force_push_allowlist_deploy_keys": "enable_force_push_allowlist",
}


def _files(**file: Any) -> dict[str, Any]:
    """The file in the second place of a commit, after a good one."""
    return REPO | {"files": [{"operation": "create", "path": "a", "content": ""}, file]}


MISSING_FILE_INPUTS = [
    ({"operation": "create", "path": "b"}, "operation 'create', path 'b': content is needed"),
    ({"operation": "update", "path": "b", "sha": "1"}, "operation 'update', path 'b': content is needed"),
    ({"operation": "upload", "path": "b"}, "operation 'upload', path 'b': content is needed"),
    ({"operation": "update", "path": "b", "content": ""}, "operation 'update', path 'b': sha is needed"),
    ({"operation": "delete", "path": "b"}, "operation 'delete', path 'b': sha is needed"),
    ({"operation": "rename", "path": "b"}, "operation 'rename', path 'b': from_path is needed"),
    (
        {"operation": "rename", "path": "b", "from_path": "c", "content": "x"},
        'content is taken only if operation is "create" or "update" or "upload"',
    ),
    (
        {"operation": "delete", "path": "b", "from_path": "c", "sha": "1"},
        'from_path is taken only if operation is "update" or "upload" or "rename"',
    ),
    (
        {"operation": "create", "path": "b", "from_path": "c", "content": "x"},
        'from_path is taken only if operation is "update" or "upload" or "rename"',
    ),
    (
        {"operation": "create", "path": "b", "sha": "1", "content": "x"},
        'sha is taken only if operation is "update" or "upload" or "rename" or "delete"',
    ),
]


OF_SEVERAL_FILES = pytest.mark.parametrize(
    ("group", "operation", "branches"),
    [
        (WRITE, "RepoChangeFiles", {}),
        (DELETE, "RepoChangeAndDeleteFiles", {}),
        (EXECUTE, "RepoForcePushFiles", {"branch": "main", "new_branch": "old"}),
    ],
)


@pytest.mark.parametrize(("file", "why"), MISSING_FILE_INPUTS)
@OF_SEVERAL_FILES
def test_a_file_without_its_inputs_is_named(offline, group, operation, branches, file, why) -> None:
    with pytest.raises(ToolError) as refusal:
        offline.op(group, operation, **branches, **_files(**file))

    assert "  - files.1 - " in str(refusal.value)
    assert why in str(refusal.value)


@pytest.mark.parametrize(
    ("file", "empty"),
    [
        ({"operation": "update", "content": "x", "sha": ""}, "sha"),
        ({"operation": "upload", "content": "x", "sha": ""}, "sha"),
        ({"operation": "delete", "sha": ""}, "sha"),
        ({"operation": "rename", "from_path": ""}, "from_path"),
    ],
)
@OF_SEVERAL_FILES
def test_an_empty_input_of_a_file_does_not_count_as_given(offline, group, operation, branches, file, empty) -> None:
    with pytest.raises(ToolError, match=rf"  - files\.1\.{empty} - must not be empty: "):
        offline.op(group, operation, **branches, **_files(path="b", **file))


@OF_SEVERAL_FILES
def test_a_commit_of_no_files_is_refused(offline, group, operation, branches) -> None:
    with pytest.raises(ToolError, match="  - files - must not be empty: "):
        offline.op(group, operation, **REPO, **branches, files=[])


def test_a_deletion_is_not_taken_among_the_edits(offline: AgentSimulator) -> None:
    with pytest.raises(ToolError) as refusal:
        offline.op(WRITE, "RepoChangeFiles", **_files(operation="delete", path="b", sha="1"))

    assert str(refusal.value) == (
        "RepoChangeFiles does not delete files, and nothing was changed: b. "
        "RepoChangeAndDeleteFiles in gitea_delete takes the same params and deletes too"
    )


@pytest.mark.parametrize(
    ("branches", "why"),
    [
        ({"branch": "main"}, "  - new_branch - Field required"),
        ({"new_branch": "main"}, "  - branch - Field required"),
        ({"branch": "main", "new_branch": ""}, "  - new_branch - must not be empty: name the branch to overwrite"),
        ({"branch": "", "new_branch": "main"}, "  - branch - must not be empty: name the branch to start from"),
        ({"branch": "main", "new_branch": "main"}, "new_branch and branch are both 'main': "),
    ],
)
def test_a_force_push_that_would_overwrite_nothing_is_refused(offline, branches, why) -> None:
    with pytest.raises(ToolError) as refusal:
        offline.op(EXECUTE, "RepoForcePushFiles", **branches, **_files(operation="create", path="b", content=""))

    assert why in str(refusal.value)


# Inputs that make another kind of action out of an operation, and the operation that has them.
APART = {"force_push": "RepoForcePushFiles", "force_merge": "RepoForceMergePullRequest"}


@pytest.mark.parametrize(
    ("operation", "wire"), [(name, wire) for name, row in TABLE.items() for wire in row.get("closed", {})]
)
def test_a_closed_input_is_refused_with_the_reason(offline, operation: str, wire: str) -> None:
    row = TABLE[operation]
    (name,) = (field.name for field in inputs_of(endpoint_of(operation)) if field.wire == wire)

    with pytest.raises(ToolError) as refusal:
        offline.op(row["group"], operation, **{name: True})

    assert f"  - {name} - {row['closed'][wire]} (got True)" in str(refusal.value)
    if wire in APART:
        assert f"{APART[wire]} in {TABLE[APART[wire]]['group']}" in row["closed"][wire]


def test_no_operation_leaves_it_to_the_caller_to_force() -> None:
    assert [name for name in TABLE if APART.keys() & {field.wire for field in open_inputs(name)}] == []
    assert all(TABLE[name]["fixed"] == {wire: "true"} for wire, name in APART.items())


@pytest.mark.parametrize(
    ("group", "operation", "params", "missing"),
    [
        (WRITE, "RepoUpdateTopics", REPO, ["topics"]),
        (WRITE, "IssueReplaceLabels", REPO | {"index": 1}, ["labels"]),
        (WRITE, "IssueEditLabel", REPO | {"id": 1, "color": "#fff"}, ["is_archived"]),
        (WRITE, "OrgEditLabel", {"org": "o", "id": 1, "color": "#fff"}, ["is_archived"]),
        (ADMIN, "RepoEditGitHook", REPO | {"id": "update"}, ["content"]),
        (WRITE, "UpdateRepoVariable", REPO | {"variablename": "V", "value": "s3cret"}, ["description"]),
        (WRITE, "UpdateOrgVariable", {"org": "o", "variablename": "V", "value": "s3cret"}, ["description"]),
        (WRITE, "UpdateUserVariable", {"variablename": "V", "value": "s3cret"}, ["description"]),
        (WRITE, "UpdateRepoSecret", REPO | {"secretname": "S", "data": "s3cret"}, ["description"]),
        (WRITE, "UpdateOrgSecret", {"org": "o", "secretname": "S", "data": "s3cret"}, ["description"]),
        (WRITE, "UpdateUserSecret", {"secretname": "S", "data": "s3cret"}, ["description"]),
        (ADMIN, "RepoEditHook", REPO | {"id": 1}, ["events", "authorization_header", "branch_filter"]),
        (ADMIN, "OrgEditHook", {"org": "o", "id": 1}, ["events", "authorization_header", "branch_filter"]),
        (ADMIN, "UserEditHook", {"id": 1}, ["events", "authorization_header", "branch_filter"]),
        (ADMIN, "AdminEditHook", {"id": 1}, ["events", "authorization_header", "branch_filter"]),
        (
            ADMIN, "UserUpdateOAuth2Application", {"id": 1},
            ["confidential_client", "name", "redirect_uris", "skip_secondary_authorization"],
        ),
    ],
)
def test_an_input_whose_omission_erases_is_required(offline, group, operation, params, missing) -> None:
    with pytest.raises(ToolError) as refusal:
        offline.op(group, operation, **params)

    text = str(refusal.value)
    assert sorted(line.split()[1] for line in text.splitlines() if "Field required" in line) == sorted(missing)
    assert "s3cret" not in text


UNITS = AMENDMENTS["EditTeamOption"]["units_map"]["keys"]
ALL_BUT_TWO = {unit: "read" for unit in UNITS if unit not in ("repo.wiki", "repo.actions")}

REFUSED_IN_ADMIN = [
    # Permissions of a team.
    ("OrgEditTeam", {"id": 1, "name": "t", "units_map": {"repo.cod": "read"}}, "units_map.repo.cod.[key] - Input should be 'repo.code', "),
    ("OrgCreateTeam", {"org": "o", "name": "t", "units_map": {"repo.code": "owner"}}, "units_map.repo.code - Input should be 'none', 'read', 'write' or 'admin'"),
    ("OrgCreateTeam", {"org": "o", "name": "t", "units_map": {"repo.cod": "read"}}, "units_map.repo.cod.[key] - Input should be 'repo.code', "),
    ("OrgEditTeam", {"id": 1, "name": "t", "units_map": {"repo.code": "wirte"}}, "units_map.repo.code - Input should be 'none', 'read', 'write' or 'admin'"),
    ("OrgEditTeam", {"id": 1, "name": "t", "units_map": {}}, "units_map - misses repo.code, repo.issues, repo.ext_issues, "),
    ("OrgEditTeam", {"id": 1, "name": "t", "units_map": ALL_BUT_TWO}, "units_map - misses repo.wiki, repo.actions: "),
    ("OrgCreateTeam", {"org": "o", "name": "t", "units_map": {}}, "units_map - must not be empty: "),
    ("OrgEditTeam", {"id": 1, "name": "t", "units_map": dict.fromkeys(UNITS, "read"), "permission": "admin"}, "pass either permission or units_map, not both"),
    ("OrgCreateTeam", {"org": "o", "name": "t", "units_map": {"repo.code": "read"}, "permission": "read"}, "pass either permission or units_map, not both"),
    # Values of a closed list.
    ("RepoEditHook", REPO | HOOK | {"events": ["pull_requests"]}, "events.0 - Input should be 'create', "),
    ("RepoEditHook", REPO | HOOK | {"events": []}, "events - must not be empty: "),
    ("RepoCreateHook", REPO | NEW_HOOK | {"events": ["push", "pull_requests"]}, "events.1 - Input should be 'create', "),
    ("OrgCreateHook", {"org": "o"} | NEW_HOOK | {"events": ["x"]}, "events.0 - Input should be 'create', "),
    ("UserCreateHook", NEW_HOOK | {"events": []}, "events - must not be empty: name an event to send"),
    ("AdminCreateHook", NEW_HOOK | {"events": ["x"]}, "events.0 - Input should be 'create', "),
    # An input that Gitea forgets, and an empty value that it skips.
    ("RepoForceMergePullRequest", REPO | {"index": 1, "do": "merge", "merge_when_checks_succeed": True}, "merge_when_checks_succeed - Gitea schedules such a merge without force_merge; "),
    (
        "UserUpdateOAuth2Application",
        {"id": 1, "name": "n", "redirect_uris": [], "confidential_client": True, "skip_secondary_authorization": True},
        "redirect_uris - must not be empty: ",
    ),
    # A restriction of a branch that would stay as it is.
    *(
        (operation, rule | given | {name: True}, f"{name} is taken only if {other} is true in the same call")
        for operation, rule in (("RepoEditBranchProtection", RULE), ("RepoCreateBranchProtection", NEW_RULE))
        for name, other in SWITCHED_BY.items()
        for given in ({}, {other: False})
    ),
    *(
        ("RepoEditBranchProtection", RULE | {name: False}, f"{name} is taken only if {other} is given")
        for name, other in SWITCHED_BY.items()
    ),
    ("RepoCreateBranchProtection", NEW_RULE | {"enable_force_push": True}, "enable_force_push is taken only if enable_push is true in the same call"),
    *(
        (operation, rule | {f"bypass_allowlist_{who}": ["x"]}, f"bypass_allowlist_{who} is taken only if enable_bypass_allowlist is true in the same call")
        for operation, rule in (("RepoEditBranchProtection", RULE), ("RepoCreateBranchProtection", NEW_RULE))
        for who in ("usernames", "teams")
    ),
]

REFUSED = [
    # Labels.
    ("IssueAddLabel", REPO | {"index": 1, "labels": []}, "labels - must not be empty: pass a label to add"),
    ("IssueReplaceLabels", REPO | {"index": 1, "labels": [1, "bug"]}, "labels.list[int].1 - Input should be a valid integer"),
    ("IssueCreateIssue", REPO | {"title": "t", "labels": [1, "bug"]}, "labels.list[int].1 - Input should be a valid integer"),
    ("RepoCreatePullRequest", REPO | {"title": "t", "head": "h", "base": "b", "labels": ["bug", 1]}, "labels.list[str].1 - Input should be a valid string"),
    # An issue.
    ("IssueCreateIssue", REPO | {"title": "t"}, "body must contain a <brief>"),
    ("IssueEditIssue", REPO | {"index": 1, "body": "no summary"}, "body must contain a <brief>"),
    ("IssueCreateIssue", REPO | {"title": "t", "milestone": 0}, "milestone - must not be 0: omit it for no milestone"),
    ("IssueEditIssue", REPO | {"index": 1, "state": "close"}, "state - Input should be 'open' or 'closed'"),
    (
        "IssueEditIssue", REPO | {"index": 1, "due_date": "2026-01-31T00:00:00Z", "unset_due_date": True},
        "pass either due_date or unset_due_date, not both",
    ),
    ("IssueCreateIssueBlocking", REPO | {"index": 1}, "body_index - Field required"),
    # Settings of a repository.
    ("RepoEdit", REPO | {"external_wiki": {"external_wiki_url": "https://x.test"}}, "external_wiki is taken only if has_wiki is true"),
    ("RepoEdit", REPO | {"external_tracker": TRACKER, "has_issues": False}, "external_tracker is taken only if has_issues is true"),
    ("RepoEdit", REPO | {"internal_tracker": BUILT_IN}, "internal_tracker is taken only if has_issues is true"),
    ("RepoEdit", REPO | {"projects_mode": "repo"}, "projects_mode is taken only if has_projects is true"),
    ("RepoEdit", REPO | {"default_branch": ""}, "default_branch - must not be empty: "),
    # Values of a closed list.
    ("RepoEdit", REPO | {"default_merge_style": "sqush"}, "default_merge_style - Input should be 'merge', "),
    ("RepoEdit", REPO | {"default_update_style": "rebse", "name": "n"}, "default_update_style - Input should be 'merge' or 'rebase'"),
    ("RepoEdit", REPO | {"has_issues": True, "external_tracker": TRACKER | {"external_tracker_style": "x"}}, "external_tracker_style - Input should be 'numeric', "),
    ("NotifyReadList", {"status_types": ["unraed"]}, "status_types.0 - Input should be 'unread', 'read' or 'pinned'"),
    ("NotifyReadRepoList", REPO | {"status_types": ["unraed"]}, "status_types.0 - Input should be 'unread', 'read' or 'pinned'"),
    ("NotifyReadList", {"status_types": ["pinned"], "all": True}, "pass either status_types or all, not both"),
    ("NotifyReadRepoList", REPO | {"status_types": ["pinned"], "all": True}, "pass either status_types or all, not both"),
    ("NotifyReadList", {"all": "yes"}, "all - Input should be a valid boolean"),
    ("NotifyReadRepoList", REPO | {"all": "yes"}, "all - Input should be a valid boolean"),
    ("NotifyReadList", {"to_status": "done"}, "to_status - Input should be 'unread', 'read' or 'pinned'"),
    ("NotifyReadRepoList", REPO | {"to_status": "done"}, "to_status - Input should be "),
    ("NotifyReadThread", {"id": 1, "to_status": "done"}, "to_status - Input should be "),
    ("UpdateUserSettings", {"diff_view_style": "splitt"}, "diff_view_style - Input should be 'unified' or 'split'"),
    # An empty value that Gitea skips, and an input that another one switches off.
    ("RepoEditRelease", REPO | {"id": 1, "body": ""}, "body - must not be empty: omit it to keep the text"),
    ("RepoEditRelease", REPO | {"id": 1, "name": ""}, "name - must not be empty: "),
    ("RepoEditRelease", REPO | {"id": 1, "tag_name": ""}, "tag_name - must not be empty: "),
    ("RepoEditRelease", REPO | {"id": 1, "target_commitish": ""}, "target_commitish - must not be empty: "),
    ("RepoEditPullRequest", REPO | {"index": 1, "title": ""}, "title - must not be empty: "),
    ("RepoEditPullRequest", REPO | {"index": 1, "base": ""}, "base - must not be empty: "),
    ("RepoEditPullRequest", REPO | {"index": 1, "milestone": 0}, "milestone - must not be 0: IssueEditIssue with milestone = 0"),
    ("RepoEditPullRequest", REPO | {"index": 1, "state": "close"}, "state - Input should be 'open' or 'closed'"),
    (
        "RepoEditPullRequest", REPO | {"index": 1, "due_date": "2026-01-31T00:00:00Z", "unset_due_date": True},
        "pass either due_date or unset_due_date, not both",
    ),
    ("IssueEditMilestone", REPO | {"id": "1", "title": ""}, "title - must not be empty: "),
    ("IssueEditIssue", REPO | {"index": 1, "title": ""}, "title - must not be empty: "),
    ("UpdateRepoVariable", REPO | {"variablename": "V", "value": "1", "description": "", "name": ""}, "name - must not be empty: "),
    ("RepoEditReleaseAttachment", REPO | {"id": 1, "attachment_id": 1, "name": ""}, "name - must not be empty: "),
    ("CreateCurrentUserRepo", {"name": "r", "private": True, "license": "MIT"}, "license is taken only if auto_init is true"),
    ("CreateOrgRepo", {"org": "o", "name": "r", "private": True, "gitignores": "Go"}, "gitignores is taken only if auto_init is true"),
    ("CreateCurrentUserRepo", {"name": "r", "private": True, "auto_init": False, "readme": "Default"}, "readme is taken only if auto_init is true"),
    ("RepoUpdateFile", REPO | {"filepath": "b", "content": "x", "from_path": "a"}, "from_path is taken only if sha is given"),
    ("RepoUpdateFile", REPO | {"filepath": "b", "content": "x", "from_path": "a", "sha": ""}, "sha - must not be empty: "),
]


@pytest.mark.parametrize(
    ("group", "operation", "params", "why"),
    [(WRITE, *refused) for refused in REFUSED] + [(ADMIN, *refused) for refused in REFUSED_IN_ADMIN],
)
def test_what_gitea_would_skip_is_refused(offline, group, operation, params, why) -> None:
    with pytest.raises(ToolError) as refusal:
        offline.op(group, operation, **params)

    assert why in str(refusal.value)


ALL_ON = dict.fromkeys(("enable_push", "enable_force_push", *SWITCHED_BY, "enable_bypass_allowlist"), True)


@pytest.mark.parametrize(
    ("operation", "params"),
    [
        ("RepoEditBranchProtection", RULE | {"enable_push": True, "enable_push_whitelist": True}),
        ("RepoEditBranchProtection", RULE | {"enable_push": True, "enable_push_whitelist": False}),
        # A rule as it was read, with everything off.
        ("RepoEditBranchProtection", RULE | dict.fromkeys(ALL_ON, False) | {"bypass_allowlist_usernames": []}),
        ("RepoEditBranchProtection", RULE | ALL_ON | {"bypass_allowlist_usernames": ["x"]}),
        ("RepoEditBranchProtection", RULE | {"enable_force_push": True}),
        ("RepoCreateBranchProtection", NEW_RULE | ALL_ON | {"bypass_allowlist_teams": ["x"]}),
        ("RepoCreateBranchProtection", NEW_RULE | dict.fromkeys(SWITCHED_BY, False) | {"enable_force_push": False}),
    ],
)
def test_what_gitea_does_as_asked_is_not_refused(operation: str, params: dict[str, Any]) -> None:
    gitea = Gitea()

    assert gitea.call(ADMIN, operation, **params) is None
    (request,) = gitea.requests
    in_path = {"owner", "repo", "name"}
    assert json.loads(request.content) == {name: value for name, value in params.items() if name not in in_path}


@pytest.mark.parametrize(
    ("switch", "name", "whole"),
    [
        ("has_issues", "internal_tracker", BUILT_IN),
        ("has_issues", "external_tracker", TRACKER),
        ("has_wiki", "external_wiki", {"external_wiki_url": "https://x.test"}),
    ],
)
def test_an_object_that_gitea_replaces_is_needed_whole(offline: AgentSimulator, switch, name, whole) -> None:
    for left_out in whole:
        part = {field: value for field, value in whole.items() if field != left_out}
        with pytest.raises(ToolError, match=f"  - {name}.{left_out} - Field required"):
            offline.op(WRITE, "RepoEdit", **REPO, **{switch: True, name: part})


@pytest.mark.parametrize(
    ("group", "operation", "params", "why"),
    [
        ("gitea_read", "IssueGetMilestonesList", REPO | {"state": "close"}, "state - Input should be 'open', 'closed' or 'all'"),
        ("gitea_read", "NotifyGetList", {"status_types": ["x"]}, "status_types.0 - Input should be "),
        ("gitea_read", "NotifyGetRepoList", REPO | {"status_types": ["x"]}, "status_types.0 - Input should be "),
        ("gitea_read", "NotifyGetList", {"status_types": ["read"], "all": True}, "pass either status_types or all"),
        ("gitea_read", "NotifyGetRepoList", REPO | {"status_types": ["read"], "all": True}, "pass either status_types or all"),
        ("gitea_read", "IssueListIssues", REPO | {"labels": ""}, "labels - must not be empty: "),
        ("gitea_read", "IssueListIssues", REPO | {"milestones": ""}, "milestones - must not be empty: "),
        ("gitea_read", "IssueSearchIssues", {"labels": ""}, "labels - must not be empty: "),
        ("gitea_read", "IssueSearchIssues", {"milestones": ""}, "milestones - must not be empty: "),
        ("gitea_read", "RepoGetContentsExt", REPO | {"includes": "lfs_metadata,file_content"}, "includes: file_content is not taken, "),
    ],
)
def test_the_same_in_other_groups(offline: AgentSimulator, group, operation, params, why) -> None:
    with pytest.raises(ToolError) as refusal:
        offline.op(group, operation, **params)

    assert why in str(refusal.value)


def test_new_hooks_take_the_events_that_an_edit_takes(offline: AgentSimulator) -> None:
    for operation in ("RepoCreateHook", "OrgCreateHook", "UserCreateHook", "AdminCreateHook"):
        events = offline.op(ADMIN, "schema", op=operation)["properties"]["events"]
        assert events["items"]["enum"] == AMENDMENTS["EditHookOption"]["events"]["enum"]
        assert events["minItems"] == 1


# -- Checks that ask Gitea first --

BUG, LOW, HIGH = (
    {"id": 1, "name": "bug", "exclusive": False},
    {"id": 2, "name": "prio/low", "exclusive": True},
    {"id": 3, "name": "prio/high", "exclusive": True},
)
ORG = {"id": 9, "name": "org", "exclusive": False}
TWICE = [{"id": i, "name": "twice", "exclusive": False} for i in (5, 6)]
MILESTONE = {"id": 4, "title": "1.0"}


class Gitea:
    """Answers the lookups and collects the other requests."""

    def __init__(self, **found: Any) -> None:
        base = "/api/v1/repos/me/proj"
        self.found: dict[str, Any] = {
            base: {"mirror": False, "empty": False, "owner": {"type": "Organization"}},
            f"{base}/labels": [BUG, LOW, HIGH, *TWICE],
            "/api/v1/orgs/me/labels": [ORG, BUG | {"id": 8}],
            f"{base}/milestones": [MILESTONE],
            f"{base}/milestones/4": MILESTONE,
            # The name of another milestone is this number.
            f"{base}/milestones/7": {"id": 4, "title": "7"},
            "/api/v1/user": {"login": "Me", "email": "me@example.com"},
        } | found
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET" and request.url.path in self.found:
            answer = self.found[request.url.path]
            headers = {"X-Total-Count": str(len(answer))} if isinstance(answer, list) else {}
            return httpx2.Response(200, json=answer, headers=headers)
        if request.method == "GET" and not request.url.path.endswith("/issues"):
            return httpx2.Response(404, json={"message": "not found"})
        self.requests.append(request)
        return httpx2.Response(200, json=[], headers={"X-Total-Count": "0"})

    def call(self, group: str, operation: str, **params: Any) -> Any:
        with agent_session(mock_client(self)) as agent:
            result = agent.outcome(group, operation, **params)
        return result.content[0].text if result.is_error else None


LABELLED = {
    "IssueAddLabel": {"index": 1},
    "IssueReplaceLabels": {"index": 1},
    "RepoEditPullRequest": {"index": 1},
    "RepoCreatePullRequest": {"title": "t", "head": "h", "base": "b", "body": "<brief>b</brief>"},
    "IssueCreateIssue": {"title": "t", "body": "<brief>b</brief>"},
}


@pytest.mark.parametrize("operation", LABELLED)
@pytest.mark.parametrize(
    ("labels", "sent"),
    [([1, 9], [1, 9]), (["bug", "org"], [1, 9]), (["prio/low", "bug"], [2, 1]), ([5], [5]), ([8], [8])],
)
def test_known_labels_are_sent_by_id(operation: str, labels: Any, sent: list[int]) -> None:
    gitea = Gitea()

    assert gitea.call(WRITE, operation, **REPO, **LABELLED[operation], labels=labels) is None
    (request,) = gitea.requests
    assert json.loads(request.content)["labels"] == sent


@pytest.mark.parametrize("operation", LABELLED)
@pytest.mark.parametrize(
    ("labels", "why"),
    [
        ([1, 99], "labels: me/proj has no 99, and nothing was changed. "),
        (["bug", "bgu"], "labels: me/proj has no 'bgu', and nothing was changed. "),
        (["twice"], "labels: 'twice' is the name of several labels, pass one of the IDs [5, 6]"),
        ([3, 1, 2], "labels: 'prio/high' and 'prio/low' exclude each other, pass one of them"),
    ],
)
def test_labels_that_gitea_would_drop_are_refused(operation: str, labels: Any, why: str) -> None:
    gitea = Gitea()

    assert gitea.call(WRITE, operation, **REPO, **LABELLED[operation], labels=labels).startswith(why)
    assert gitea.requests == []


def test_a_refused_label_comes_with_the_known_ones() -> None:
    of_a_user = Gitea(**{"/api/v1/repos/me/proj": {"owner": {"type": "User"}}})

    error = of_a_user.call(WRITE, "IssueAddLabel", **REPO, index=1, labels=["org"])

    assert error.endswith(": 'bug' (1), 'prio/high' (3), 'prio/low' (2), 'twice' (5), 'twice' (6)")


def test_labels_of_an_organization_that_the_token_may_not_see_are_not_called_unknown() -> None:
    gitea = Gitea()
    del gitea.found["/api/v1/orgs/me/labels"]

    error = gitea.call(WRITE, "IssueAddLabel", **REPO, index=1, labels=["org"])

    assert error.startswith("API 404 GET /orgs/me/labels")
    assert gitea.requests == []


@pytest.mark.parametrize("operation", [name for name in LABELLED if name != "IssueAddLabel"])
def test_no_labels_are_sent_as_an_empty_list_and_need_no_lookup(operation: str) -> None:
    gitea = Gitea(**{"/api/v1/repos/me/proj/labels": "must not be read"})

    assert gitea.call(WRITE, operation, **REPO, **LABELLED[operation], labels=[]) is None
    (request,) = gitea.requests
    assert json.loads(request.content)["labels"] == []


@pytest.mark.parametrize(("milestone", "known"), [(4, True), (5, False), (7, False), (-1, False)])
@pytest.mark.parametrize(
    ("operation", "params"),
    [
        ("IssueCreateIssue", LABELLED["IssueCreateIssue"]),
        ("IssueEditIssue", {"index": 1}),
        ("RepoEditPullRequest", {"index": 1}),
    ],
)
def test_an_issue_gets_a_milestone_of_its_repository_or_none(operation, params, milestone: int, known: bool) -> None:
    gitea = Gitea()

    error = gitea.call(WRITE, operation, **REPO, **params, milestone=milestone)

    assert (error is None, len(gitea.requests)) == (known, known)
    assert known or error.startswith(f"milestone: me/proj has no milestone {milestone}, ")


OF_A_USER = {"/api/v1/repos/me/proj": {"owner": {"type": "User"}}}


@pytest.mark.parametrize(
    ("operation", "found", "reviewers", "why"),
    [
        ("RepoCreatePullRequest", {}, {"reviewers": ["you", "ME"]}, "reviewers: ME is the user of the token, "),
        ("RepoCreatePullRequest", {}, {"reviewers": ["me@example.com"]}, "reviewers: me@example.com is the user "),
        ("RepoCreatePullRequest", {}, {"reviewers": ["you"], "team_reviewers": ["team"]}, None),
        ("RepoCreatePullRequest", OF_A_USER, {"reviewers": ["you"], "team_reviewers": []}, None),
        ("RepoCreatePullRequest", OF_A_USER, {"team_reviewers": ["team"]}, "team_reviewers: me/proj belongs to a user, "),
        ("RepoCreatePullReviewRequests", OF_A_USER, {"team_reviewers": ["team"]}, "team_reviewers: me/proj belongs to a user, "),
        # Gitea itself refuses the author here, and it may be somebody else than the user of the token.
        ("RepoCreatePullReviewRequests", {}, {"reviewers": ["me"], "team_reviewers": ["team"]}, None),
    ],
)
def test_a_reviewer_who_cannot_be_one_is_refused(operation, found, reviewers, why) -> None:
    gitea = Gitea(**found)

    error = gitea.call(WRITE, operation, **REPO, **LABELLED.get(operation, {"index": 1}), **reviewers)

    assert error is None if why is None else error.startswith(why)
    assert [json.loads(r.content).items() >= reviewers.items() for r in gitea.requests] == [True] * (why is None)


def test_a_token_that_does_not_tell_its_user_gets_another_way_to_the_reviewers() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        return httpx2.Response(403, json={"message": "token does not have at least one of required scope(s)"})

    with agent_session(mock_client(handler)) as agent, pytest.raises(ToolError) as refusal:
        agent.op(WRITE, "RepoCreatePullRequest", **REPO, **LABELLED["RepoCreatePullRequest"], reviewers=["you"])

    assert "no scope read:user" in str(refusal.value)
    assert "add them with RepoCreatePullReviewRequests" in str(refusal.value)


@pytest.mark.parametrize(
    ("filters", "why"),
    [
        ({"labels": "bug,prio/low", "milestones": "1.0,4"}, None),
        ({"labels": "bug,bgu"}, "labels: me/proj has no label 'bgu', "),
        ({"labels": "org"}, "labels: me/proj has no label 'org', "),
        ({"milestones": "1.0,2.0"}, "milestones: me/proj has no milestone '2.0', "),
        ({"milestones": "5"}, "milestones: me/proj has no milestone '5', "),
    ],
)
def test_an_issue_list_is_not_filtered_by_what_is_not_there(filters, why) -> None:
    gitea = Gitea()

    error = gitea.call("gitea_read", "IssueListIssues", **REPO, **filters)

    assert error is None if why is None else error.startswith(why)
    assert len(gitea.requests) == (why is None)


ISSUE = {"number": 1, "title": "t", "labels": [BUG], "milestone": MILESTONE}
BARE = {"number": 2, "title": "u", "labels": None, "milestone": None}


@pytest.mark.parametrize(
    ("filters", "issues", "why"),
    [
        ({"labels": "bug,bgu"}, [ISSUE], None),
        ({"labels": "BUG", "milestones": "1.0"}, [ISSUE], None),
        ({"labels": "bgu"}, [], None),
        ({}, [BARE], None),
        ({"labels": "bgu"}, [ISSUE, BARE], "labels: Gitea knows none of 'bgu' "),
        ({"milestones": "2.0"}, [ISSUE, BARE], "milestones: Gitea knows none of '2.0' "),
    ],
)
def test_a_search_whose_filter_was_dropped_is_an_error(filters, issues, why) -> None:
    gitea = Gitea(**{"/api/v1/repos/issues/search": issues})

    error = gitea.call("gitea_read", "IssueSearchIssues", **filters)

    assert error is None if why is None else error.startswith(why)


@pytest.mark.parametrize(
    ("found", "edit", "why"),
    [
        ({}, {"default_branch": "mian"}, "default_branch: me/proj has no branch 'mian', "),
        ({"/api/v1/repos/me/proj/branches/a/b": {}}, {"default_branch": "a/b"}, None),
        ({"/api/v1/repos/me/proj": {"empty": True}}, {"default_branch": "any"}, None),
        ({}, {"mirror_interval": "8h", "enable_prune": True}, "me/proj is not a pull mirror, so it does not take enable_prune, mirror_interval, "),
        ({}, {"mirror_token": "s3cret"}, "me/proj is not a pull mirror, so it does not take mirror_token, "),
        ({"/api/v1/repos/me/proj": {"mirror": True, "empty": False}}, {"mirror_token": "s3cret"}, None),
        ({"/api/v1/repos/me/proj": None}, {"description": "no lookup"}, None),
    ],
)
def test_a_setting_that_gitea_would_skip_is_refused(found, edit, why) -> None:
    gitea = Gitea(**found)

    error = gitea.call(WRITE, "RepoEdit", **REPO, **edit)

    assert error is None if why is None else error.startswith(why)
    assert len(gitea.requests) == (why is None)
