"""On a real Gitea: a refused call has changed nothing, an accepted one what it says and no more."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from typing import Any

import pytest
from conftest import ADMIN_USER, AgentSimulator, agent_session, file_text
from mcp_plinth import ToolError

from gitea_mcp import GiteaClient, Settings

pytestmark = pytest.mark.integration

WRITE, READ, ADMIN = "gitea_write", "gitea_read", "gitea_admin_write"
ORG = f"refusals-{time.time_ns()}"
REPO = {"owner": ORG, "repo": "repo"}
BRIEF = "<brief>b</brief>"


@pytest.fixture(scope="module", autouse=True)
def world(agent: AgentSimulator) -> Iterator[None]:
    """A repository of an organization, because only those have labels from outside."""
    with ExitStack() as cleanup:
        agent.op(WRITE, "OrgCreate", username=ORG, visibility="private")
        cleanup.callback(agent.op, "gitea_delete", "OrgDelete", org=ORG)
        agent.op(WRITE, "CreateOrgRepo", org=ORG, name="repo", private=True, auto_init=True, default_branch="main")
        cleanup.callback(agent.op, "gitea_delete", "RepoDelete", **REPO)
        yield


def _refused(
    agent: AgentSimulator, state: Callable[[], Any], why: str, operation: str, group: str = WRITE, **params: Any
) -> None:
    before = state()
    with pytest.raises(ToolError, match=why):
        agent.op(group, operation, **params)
    assert state() == before


def _changed(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """The fields that differ; one that Gitea leaves out is None."""
    fields = before.keys() | after.keys()
    return {k: after.get(k) for k in fields if after.get(k) != before.get(k) and k != "updated_at"}


# -- An omission that erases --


def test_files(agent: AgentSimulator) -> None:
    def files() -> dict[str, str]:
        listed = agent.op(READ, "RepoGetDirContents", **REPO, filepath="dir")
        found = {item["path"]: file_text(agent, **REPO, filepath=item["path"]) for item in listed}
        return found | {"commit": agent.op(READ, "RepoGetBranch", **REPO, branch="main")["commit"]["id"]}

    def sha(path: str) -> str:
        return agent.op(READ, "RepoGetContents", **REPO, filepath=path)["sha"]

    def commit(*changes: dict[str, Any]) -> dict[str, str]:
        agent.op("gitea_delete", "RepoChangeAndDeleteFiles", **REPO, files=changes)
        return {path: text for path, text in files().items() if path != "commit"}

    old = {"dir/a": "one", "dir/b": "two"}
    assert commit(*({"operation": "create", "path": p, "content": t} for p, t in old.items())) == old
    good = {"operation": "update", "path": "dir/a", "content": "new", "sha": sha("dir/a")}
    for bad, why in [
        ({"operation": "update", "path": "dir/b", "sha": sha("dir/b")}, "path 'dir/b': content is needed"),
        ({"operation": "upload", "path": "dir/b"}, "path 'dir/b': content is needed"),
        ({"operation": "create", "path": "dir/c"}, "path 'dir/c': content is needed"),
        ({"operation": "update", "path": "dir/b", "content": "x"}, "path 'dir/b': sha is needed"),
        ({"operation": "delete", "path": "dir/b"}, "path 'dir/b': sha is needed"),
        ({"operation": "rename", "path": "dir/c"}, "path 'dir/c': from_path is needed"),
        ({"operation": "delete", "path": "dir/b", "from_path": "dir/a", "sha": sha("dir/a")}, "from_path is taken only if"),
        ({"operation": "create", "path": "dir/c", "from_path": "dir/a", "content": "x"}, "from_path is taken only if"),
        ({"operation": "update", "path": "dir/b", "content": "x", "sha": ""}, "sha - must not be empty"),
        ({"operation": "delete", "path": "dir/b", "sha": ""}, "sha - must not be empty"),
        ({"operation": "rename", "path": "dir/b", "from_path": ""}, "from_path - must not be empty"),
    ]:
        for group, operation in [(WRITE, "RepoChangeFiles"), ("gitea_delete", "RepoChangeAndDeleteFiles")]:
            _refused(agent, files, rf"files\.1\b.*{why}", operation, group, **REPO, files=[good, bad])
    for group, operation in [(WRITE, "RepoChangeFiles"), ("gitea_delete", "RepoChangeAndDeleteFiles")]:
        _refused(agent, files, "files - must not be empty", operation, group, **REPO, files=[])
    for sha_, why in [({}, "from_path is taken only if sha is given"), ({"sha": ""}, "sha - must not be empty")]:
        _refused(
            agent, files, why,
            "RepoUpdateFile", **REPO, filepath="dir/c", content="x", from_path="dir/a", **sha_,
        )

    assert commit(good) == old | {"dir/a": "new"}
    assert commit({"operation": "update", "path": "dir/a", "content": "", "sha": sha("dir/a")}) == old | {"dir/a": ""}
    assert commit({"operation": "rename", "path": "dir/c", "from_path": "dir/b"}) == {"dir/a": "", "dir/c": "two"}
    moved = {"operation": "update", "path": "dir/d", "from_path": "dir/c", "content": "3", "sha": sha("dir/c")}
    assert commit(moved) == {"dir/a": "", "dir/d": "3"}
    assert commit({"operation": "delete", "path": "dir/a", "sha": sha("dir/a")}) == {"dir/d": "3"}


def test_a_force_push_of_no_files(agent: AgentSimulator) -> None:
    agent.op(WRITE, "RepoCreateFile", **REPO, filepath="own", content="x", new_branch="target")

    def state() -> tuple[list[str], list[str]]:
        commits = agent.op(READ, "RepoGetAllCommits", **REPO, sha="target")["items"]
        return [commit["sha"] for commit in commits], [
            entry["path"] for entry in agent.op(READ, "RepoGetContentsList", **REPO, ref="target")
        ]

    assert "own" in state()[1]
    _refused(
        agent, state, "files - must not be empty",
        "RepoForcePushFiles", "gitea_execute", **REPO, branch="main", new_branch="target", files=[],
    )


def test_topics(agent: AgentSimulator) -> None:
    def topics() -> list[str]:
        return sorted(agent.op(READ, "RepoListTopics", **REPO))

    agent.op(WRITE, "RepoUpdateTopics", **REPO, topics=["cat", "dog"])
    _refused(agent, topics, "topics - Field required", "RepoUpdateTopics", **REPO)
    assert topics() == ["cat", "dog"]
    agent.op(WRITE, "RepoUpdateTopics", **REPO, topics=[])
    assert topics() == []


def test_a_git_hook(agent: AgentSimulator) -> None:
    hook = REPO | {"id": "update"}

    def state() -> dict[str, Any]:
        return agent.op(READ, "RepoGetGitHook", **hook)

    agent.op(ADMIN, "RepoEditGitHook", **hook, content="#!/bin/sh\nexit 0\n")
    _refused(agent, state, "content - Field required", "RepoEditGitHook", ADMIN, **hook)
    assert (state()["is_active"], state()["content"]) == (True, "#!/bin/sh\nexit 0\n")
    agent.op(ADMIN, "RepoEditGitHook", **hook, content="")
    assert state()["is_active"] is False


@pytest.mark.parametrize(
    ("level", "where"), [("Repo", REPO), ("Org", {"org": ORG}), ("User", {})]
)
def test_a_variable_and_a_secret(agent: AgentSimulator, level: str, where: dict[str, str]) -> None:
    named = where | {"variablename": "REFUSALS"}

    def variable() -> dict[str, Any]:
        return agent.op(READ, f"Get{level}Variable", **named)

    agent.op(WRITE, f"Create{level}Variable", **named, value="1", description="old")
    try:
        _refused(agent, variable, "description - Field required", f"Update{level}Variable", **named, value="2")
        before = variable()
        agent.op(WRITE, f"Update{level}Variable", **named, value="2", description="old")
        assert _changed(before, variable()) == {"data": "2"}
        agent.op(WRITE, f"Update{level}Variable", **named, value="2", description="")
        assert variable()["description"] == ""
    finally:
        agent.op("gitea_delete", f"Delete{level}Variable", **named)
    if level == "User":
        return  # Gitea does not list the secrets of a user.

    secret = where | {"secretname": "REFUSALS", "data": "s3cret"}
    lists = {"Repo": "RepoListActionsSecrets", "Org": "OrgListActionsSecrets"}

    def secrets() -> list[dict[str, Any]]:
        return agent.op(READ, lists[level], **where)

    agent.op(WRITE, f"Update{level}Secret", **secret, description="old")
    _refused(agent, secrets, "description - Field required", f"Update{level}Secret", **secret)
    assert [s["description"] for s in secrets()] == ["old"]


def test_a_webhook(agent: AgentSimulator) -> None:
    config = {"url": "https://hook.test", "content_type": "json"}
    hook = REPO | {"id": agent.op(ADMIN, "RepoCreateHook", **REPO, type="gitea", config=config, events=["push"])["id"]}

    def state() -> dict[str, Any]:
        found = agent.op(READ, "RepoGetHook", **hook)
        return found | {"events": sorted(found["events"])}

    keep = {"branch_filter": "main", "authorization_header": ""}
    agent.op(ADMIN, "RepoEditHook", **hook, **keep, events=["push"])
    _refused(agent, state, "branch_filter - Field required", "RepoEditHook", ADMIN, **hook, events=["push"], authorization_header="")
    _refused(agent, state, "authorization_header - Field required", "RepoEditHook", ADMIN, **hook, events=["push"], branch_filter="main")
    _refused(agent, state, "events.0 - Input should be", "RepoEditHook", ADMIN, **hook, **keep, events=["pull_requests"])
    _refused(agent, state, "events - must not be empty", "RepoEditHook", ADMIN, **hook, **keep, events=[])

    before = state()
    assert before["branch_filter"] == "main"
    agent.op(ADMIN, "RepoEditHook", **hook, **keep, events=["issues_only", "release"])
    assert _changed(before, state()) == {"events": ["issues", "release"]}


def test_every_webhook_event_is_known_to_gitea(agent: AgentSimulator) -> None:
    schema = agent.op(ADMIN, "schema", op="RepoCreateHook")
    config = {"url": "https://events.test", "content_type": "json"}
    for event in schema["properties"]["events"]["items"]["enum"]:
        hook = agent.op(ADMIN, "RepoCreateHook", **REPO, type="gitea", config=config, events=[event])
        kinds = {"issues": "issue_", "pull_request": "pull_request_"}.get(event)
        found = hook["events"]
        assert event.removesuffix("_only") in found
        assert len(found) > 1 if kinds else len(found) == 1
        agent.op("gitea_admin_write", "RepoDeleteHook", **REPO, id=hook["id"])


def test_an_oauth2_application(agent: AgentSimulator) -> None:
    settings = {"name": "refusals", "redirect_uris": ["https://a.test/cb"]}
    settings |= {"confidential_client": True, "skip_secondary_authorization": True}
    app = {"id": agent.op(ADMIN, "UserCreateOAuth2Application", **settings)["id"]}

    def state() -> dict[str, Any]:
        return agent.op(READ, "UserGetOAuth2Application", **app)

    try:
        for name in settings:
            others = {k: v for k, v in settings.items() if k != name}
            _refused(agent, state, f"{name} - Field required", "UserUpdateOAuth2Application", ADMIN, **app, **others)
        empty = settings | {"redirect_uris": []}
        _refused(agent, state, "redirect_uris - must not be empty", "UserUpdateOAuth2Application", ADMIN, **app, **empty)
        before = state()
        agent.op(ADMIN, "UserUpdateOAuth2Application", **app, **settings | {"name": "renamed"})
        assert _changed(before, state()) == {"name": "renamed"}
    finally:
        agent.op("gitea_admin_write", "UserDeleteOAuth2Application", **app)


# -- Permissions of a team --


def test_a_team(agent: AgentSimulator) -> None:
    units = {"repo.code": "read", "repo.issues": "write"}
    team = {"id": agent.op(ADMIN, "OrgCreateTeam", org=ORG, name="team", units_map=units)["id"], "name": "team"}

    def state() -> dict[str, Any]:
        found = agent.op(READ, "OrgGetTeam", id=team["id"])
        return found | {"units": sorted(found["units"])}

    assert state()["units_map"] == units
    for bad, why in [
        ({"units_map": {"repo.code": "wirte"}}, "units_map.repo.code - Input should be"),
        ({"units_map": {"repo.cod": "write"}}, "units_map.repo.cod"),
        ({"units_map": {}}, "units_map - misses repo.code, repo.issues, "),
        ({"units_map": {"repo.code": "write"}}, "units_map - misses repo.issues, repo.ext_issues, "),
    ]:
        _refused(agent, state, why, "OrgEditTeam", ADMIN, **team, **bad)

    every = agent.op(ADMIN, "schema", op="OrgEditTeam")["properties"]["units_map"]["required"]
    both = {"units_map": dict.fromkeys(every, "write"), "permission": "admin"}
    _refused(agent, state, "pass either permission or units_map", "OrgEditTeam", ADMIN, **team, **both)
    for permission in ("read", "write", "admin", "none"):
        agent.op(ADMIN, "OrgEditTeam", **team, units_map=dict.fromkeys(every, permission))
        assert state()["units_map"] == dict.fromkeys(every, permission)
    changed = dict.fromkeys(every, "none") | units | {"repo.code": "write"}
    agent.op(ADMIN, "OrgEditTeam", **team, units_map=changed)
    assert state()["units_map"] == changed


# -- Who may push to a branch --


def test_a_branch_protection(agent: AgentSimulator) -> None:
    """The flags count: Gitea saves the names of a restriction that is off, too."""
    rule = REPO | {"name": "guarded"}
    names = {"push_whitelist_usernames": [ADMIN_USER]}

    def rules() -> list[dict[str, Any]]:
        return agent.op(READ, "RepoListBranchProtection", **REPO)

    def state() -> dict[str, Any]:
        return agent.op(READ, "RepoGetBranchProtection", **rule)

    def edit(**flags: Any) -> dict[str, Any]:
        before = state()
        agent.op(ADMIN, "RepoEditBranchProtection", **rule, **flags)
        return _changed(before, state())

    for bad, why in [
        ({"enable_push_whitelist": True} | names, "enable_push_whitelist is taken only if enable_push is true"),
        ({"enable_force_push": True}, "enable_force_push is taken only if enable_push is true"),
        ({"enable_push": True, "enable_force_push_allowlist": True}, "allowlist is taken only if enable_force_push is true"),
        ({"enable_push": True, "push_whitelist_deploy_keys": True}, "deploy_keys is taken only if enable_push_whitelist is true"),
        ({"bypass_allowlist_usernames": [ADMIN_USER]}, "usernames is taken only if enable_bypass_allowlist is true"),
    ]:
        _refused(agent, rules, why, "RepoCreateBranchProtection", ADMIN, **REPO, rule_name="guarded", **bad)
    agent.op(ADMIN, "RepoCreateBranchProtection", **REPO, rule_name="guarded", enable_push=True, enable_force_push=False)

    for flag, names_of, keys in [
        ("enable_push", "push_whitelist", "push_whitelist_deploy_keys"),
        ("enable_force_push", "force_push_allowlist", "force_push_allowlist_deploy_keys"),
    ]:
        restriction, users = f"enable_{names_of}", f"{names_of}_usernames"
        edit(**{flag: True})
        for bad, why in [
            ({restriction: True, users: [ADMIN_USER]}, f"{restriction} is taken only if {flag} is true in the same call"),
            ({restriction: True, flag: False}, f"{restriction} is taken only if {flag} is true in the same call"),
            ({keys: True, flag: True}, f"{keys} is taken only if {restriction} is true in the same call"),
        ]:
            _refused(agent, state, why, "RepoEditBranchProtection", ADMIN, **rule, **bad)
        assert edit(**{flag: True, restriction: True, users: [ADMIN_USER]}) == {restriction: True, users: [ADMIN_USER]}
        for bad, why in [
            ({restriction: False}, f"{restriction} is taken only if {flag} is given"),
            ({keys: False, flag: True}, f"{keys} is taken only if {restriction} is given"),
        ]:
            _refused(agent, state, why, "RepoEditBranchProtection", ADMIN, **rule, **bad)
        assert edit(**{flag: True, restriction: True, keys: True}) == {keys: True}
        assert edit(**{flag: True, restriction: False}) == {restriction: False, keys: False}
        # As the description says: the restriction goes with its flag and does not come back.
        edit(**{flag: True, restriction: True})
        assert edit(**{flag: False}) == {flag: False, restriction: False}
        assert edit(**{flag: True}) == {flag: True}
        assert edit(**{flag: False, restriction: False}) == {flag: False}

    bypass = {"bypass_allowlist_usernames": [ADMIN_USER]}
    _refused(agent, state, "is taken only if enable_bypass_allowlist is true", "RepoEditBranchProtection", ADMIN, **rule, **bypass)
    assert edit(enable_bypass_allowlist=True, **bypass) == {"enable_bypass_allowlist": True} | bypass
    assert edit(enable_bypass_allowlist=False) == {"enable_bypass_allowlist": False, "bypass_allowlist_usernames": []}
    assert edit(enable_bypass_allowlist=True) == {"enable_bypass_allowlist": True}


# -- Labels and filters --


@pytest.fixture(scope="module")
def labels(agent: AgentSimulator) -> dict[str, int]:
    ids = {
        name: agent.op(
            WRITE, "IssueCreateLabel", **REPO, name=name, color="#00ff00", exclusive=name.startswith("p/")
        )["id"]
        for name in ("bug", "doc", "p/low", "p/high")
    }
    return ids | {"org": agent.op(WRITE, "OrgCreateLabel", org=ORG, name="org", color="#00ff00")["id"]}


BAD_LABELS = [
    (["bug", "bgu"], "has no 'bgu', and nothing was changed"),
    ([99999], "has no 99999, and nothing was changed"),
    (["p/low", "p/high"], "'p/low' and 'p/high' exclude each other"),
]


@pytest.fixture(scope="module")
def pull(agent: AgentSimulator, labels: dict[str, int]) -> dict[str, Any]:
    agent.op(WRITE, "RepoCreateFile", **REPO, filepath="pull", content="x", new_branch="pull")
    new = REPO | {"title": "p", "head": "pull", "base": "main", "body": BRIEF}

    def count() -> int:
        return len(agent.op(READ, "RepoListPullRequests", **REPO, state="all"))

    for bad, why in BAD_LABELS:
        _refused(agent, count, why, "RepoCreatePullRequest", **new, labels=bad)
    created = agent.op(WRITE, "RepoCreatePullRequest", **new, labels=["bug", "org"])
    return REPO | {"index": created["number"]}


@pytest.fixture(scope="module")
def issue(agent: AgentSimulator, labels: dict[str, int]) -> dict[str, Any]:
    new = REPO | {"title": "i", "body": BRIEF}

    def count() -> int:
        return len(agent.op(READ, "IssueListIssues", **REPO, state="all", limit=50)["items"])

    for bad, why in BAD_LABELS:
        _refused(agent, count, why, "IssueCreateIssue", **new, labels=bad)
    _refused(agent, count, "has no milestone 99999", "IssueCreateIssue", **new, milestone=99999)
    created = agent.op(WRITE, "IssueCreateIssue", **new, labels=["bug", "org"])
    return REPO | {"index": created["number"]}


def test_labels(agent: AgentSimulator, labels: dict[str, int], issue: Any, pull: Any) -> None:
    def of(target: dict[str, Any]) -> list[str]:
        return sorted(label["name"] for label in agent.op(READ, "IssueGetLabels", **target))

    assert of(issue) == of(pull) == ["bug", "org"]
    for operation, target in [
        ("IssueAddLabel", issue), ("IssueReplaceLabels", issue), ("RepoEditPullRequest", pull),
    ]:
        for bad, why in [*BAD_LABELS, ([labels["bug"], "doc"], "labels.* - Input should be a valid")]:
            _refused(agent, lambda target=target: of(target), why, operation, **target, labels=bad)
    _refused(agent, lambda: of(issue), "pass a label to add", "IssueAddLabel", **issue, labels=[])
    _refused(agent, lambda: of(issue), "labels - Field required", "IssueReplaceLabels", **issue)

    for given in (["doc", "org"], [labels["doc"], labels["org"]]):
        for operation, target in [("IssueReplaceLabels", issue), ("RepoEditPullRequest", pull)]:
            agent.op(WRITE, operation, **target, labels=["bug"])
            assert of(target) == ["bug"]
            agent.op(WRITE, operation, **target, labels=given)
            assert of(target) == ["doc", "org"]
    agent.op(WRITE, "IssueAddLabel", **issue, labels=["p/low"])
    assert of(issue) == ["doc", "org", "p/low"]
    agent.op("gitea_delete", "IssueClearLabels", **issue)
    assert of(issue) == []
    agent.op(WRITE, "IssueAddLabel", **issue, labels=["doc"])
    for operation, target in [("IssueReplaceLabels", issue), ("RepoEditPullRequest", pull)]:
        assert of(target) != []
        agent.op(WRITE, operation, **target, labels=[])
        assert of(target) == []


def test_the_milestone_of_a_pull_request(agent: AgentSimulator, pull: Any) -> None:
    milestone = agent.op(WRITE, "IssueCreateMilestone", **REPO, title="pull")["id"]

    def state() -> Any:
        found = agent.op(READ, "RepoGetPullRequest", **pull)["milestone"]
        return found and found["id"]

    agent.op(WRITE, "RepoEditPullRequest", **pull, milestone=milestone)
    _refused(agent, state, "IssueEditIssue with milestone = 0", "RepoEditPullRequest", **pull, milestone=0)
    assert state() == milestone
    agent.op(WRITE, "IssueEditIssue", **pull, milestone=0)
    assert state() is None


def test_a_refused_edit_of_a_pull_request_changes_no_other_field(agent: AgentSimulator, pull: Any) -> None:
    def state() -> dict[str, Any]:
        found = agent.op(READ, "RepoGetPullRequest", **pull)
        return {name: found[name] for name in ("title", "state", "due_date", "milestone")}

    agent.op(WRITE, "RepoEditPullRequest", **pull, due_date="2031-05-06T10:00:00Z")
    before = state()
    assert before["due_date"] == "2031-05-06T23:59:59Z"
    for bad, why in [
        ({"state": "close"}, "state - Input should be"),
        ({"milestone": 99999}, "has no milestone 99999, and nothing was changed"),
        ({"due_date": "2032-01-01T00:00:00Z", "unset_due_date": True}, "pass either due_date or unset_due_date"),
        ({"unset_due_date": False}, "unset_due_date - must not be false"),
    ]:
        with pytest.raises(ToolError, match=why):
            agent.op(WRITE, "RepoEditPullRequest", **pull, title="other", **bad)
        assert state() == before
    agent.op(WRITE, "RepoEditPullRequest", **pull, unset_due_date=True)
    assert state()["due_date"] is None


def test_a_label_stays_in_the_archive(agent: AgentSimulator) -> None:
    label = {"name": "old", "color": "#00ff00"}
    repo_label = REPO | {"id": agent.op(WRITE, "IssueCreateLabel", **REPO, **label, is_archived=True)["id"]}
    _refused(
        agent, lambda: agent.op(READ, "OrgListLabels", org=ORG), "is_archived - Gitea ignores it here",
        "OrgCreateLabel", org=ORG, **label, is_archived=True,
    )
    org_label = {"org": ORG, "id": agent.op(WRITE, "OrgCreateLabel", org=ORG, **label)["id"]}
    agent.op(WRITE, "OrgEditLabel", **org_label, is_archived=True)

    for kind, target in [("Issue", repo_label), ("Org", org_label)]:
        def state(kind: str = kind, target: dict[str, Any] = target) -> dict[str, Any]:
            return agent.op(READ, f"{kind}GetLabel", **target)

        before = state()
        assert before["is_archived"] is True
        _refused(agent, state, "is_archived - Field required", f"{kind}EditLabel", **target, color="#ff0000")
        agent.op(WRITE, f"{kind}EditLabel", **target, color="#ff0000", is_archived=True)
        assert _changed(before, state()) == {"color": "ff0000"}


def test_filters_of_issues(agent: AgentSimulator, labels: dict[str, int]) -> None:
    milestone = agent.op(WRITE, "IssueCreateMilestone", **REPO, title="filter")["id"]
    for title, own, of in [("f1", ["bug", "doc"], {"milestone": milestone}), ("f2", ["bug"], {}), ("f3", ["org"], {})]:
        agent.op(WRITE, "IssueCreateIssue", **REPO, title=title, body=BRIEF, labels=own, **of)

    def titles(operation: str, **filters: Any) -> set[str]:
        found = agent.op(READ, operation, owner=ORG, type="issues", limit=50, **filters)["items"]
        return {i["title"] for i in found if i["title"].startswith("f")}

    in_repo = {"operation": "IssueListIssues", "repo": "repo"}
    assert titles(**in_repo, labels="bug") == {"f1", "f2"}
    assert titles(**in_repo, labels="bug,doc") == {"f1"}
    assert titles(**in_repo, milestones="filter") == titles(**in_repo, milestones=str(milestone)) == {"f1"}
    assert titles("IssueSearchIssues", labels="doc,org") == {"f1", "f3"}
    assert titles("IssueSearchIssues", milestones="filter") == {"f1"}
    for filters, why in [
        ({"labels": "bgu"}, "has no label 'bgu'"),
        ({"labels": "bug,bgu"}, "has no label 'bgu'"),
        ({"labels": "org"}, "has no label 'org'.*IssueSearchIssues"),
        ({"milestones": "fliter"}, "has no milestone 'fliter'"),
        ({"milestones": "99999"}, "has no milestone '99999'"),
    ]:
        with pytest.raises(ToolError, match=why):
            titles(**in_repo, **filters)
    for filters in ({"labels": "refusals-bgu"}, {"milestones": "refusals-fliter"}):
        with pytest.raises(ToolError, match=f"{next(iter(filters))}: Gitea knows none of"):
            titles("IssueSearchIssues", **filters)


# -- Settings of a repository --

BUILT_IN = {
    "enable_time_tracker": True, "allow_only_contributors_to_track_time": True, "enable_issue_dependencies": False,
}
EXTERNAL = {
    "external_tracker_url": "https://tracker.test", "external_tracker_style": "alphanumeric",
    "external_tracker_format": "https://tracker.test/{user}/{repo}/{index}", "external_tracker_regexp_pattern": "",
}


def test_settings_of_a_repository(agent: AgentSimulator) -> None:
    def state() -> dict[str, Any]:
        # Gitea also changes these two some time after a push.
        return agent.op(READ, "RepoGet", **REPO) | {"updated_at": None, "size": None}

    def edit(**settings: Any) -> dict[str, Any]:
        before = state()
        agent.op(WRITE, "RepoEdit", **REPO, **settings)
        return _changed(before, state())

    edit(has_issues=True, internal_tracker=BUILT_IN, has_wiki=True, has_projects=True, projects_mode="all")
    agent.op(WRITE, "RepoCreateBranch", **REPO, new_branch_name="next/1", old_ref_name="main")
    wiki = {"external_wiki_url": "https://wiki.test"}
    partial = {"enable_time_tracker": False}
    for bad, why in [
        ({"internal_tracker": BUILT_IN | partial}, "internal_tracker is taken only if has_issues is true"),
        ({"internal_tracker": partial, "has_issues": True}, "internal_tracker.enable_issue_dependencies - Field required"),
        ({"external_tracker": EXTERNAL}, "external_tracker is taken only if has_issues is true"),
        ({"external_tracker": {"external_tracker_url": "https://t.test"}, "has_issues": True}, "external_tracker_style - Field required"),
        ({"external_tracker": EXTERNAL | {"external_tracker_style": "x"}, "has_issues": True}, "external_tracker_style - Input should be"),
        ({"external_wiki": wiki}, "external_wiki is taken only if has_wiki is true"),
        ({"projects_mode": "repo"}, "projects_mode is taken only if has_projects is true"),
        ({"default_merge_style": "sqush"}, "default_merge_style - Input should be"),
        ({"default_update_style": "rebse", "name": "renamed", "description": "x"}, "default_update_style - Input should be"),
        ({"default_branch": "mian", "description": "x"}, "has no branch 'mian', and nothing was changed"),
        ({"mirror_interval": "8h0m0s", "description": "x"}, "is not a pull mirror"),
        ({"enable_prune": True}, "is not a pull mirror"),
    ]:
        _refused(agent, state, why, "RepoEdit", **REPO, **bad)

    tracker = BUILT_IN | partial
    assert edit(has_issues=True, internal_tracker=tracker) == {"internal_tracker": tracker}
    assert edit(has_projects=True, projects_mode="repo") == {"projects_mode": "repo"}
    assert edit(has_wiki=True, external_wiki=wiki) == {"external_wiki": wiki}
    assert edit(has_issues=True, external_tracker=EXTERNAL) == {"external_tracker": EXTERNAL, "internal_tracker": None}
    assert edit(default_merge_style="squash") == {"default_merge_style": "squash"}
    assert edit(default_branch="next/1") == {"default_branch": "next/1"}
    # As their descriptions say.
    assert edit(has_wiki=True) == {"external_wiki": None}
    assert edit(has_issues=True)["external_tracker"] is None


def test_a_repository_as_the_descriptions_say(agent: AgentSimulator) -> None:
    """What an edit changes beyond the fields that it names, and what stays after an error."""
    own = {"owner": ORG, "repo": "features"}
    agent.op(WRITE, "CreateOrgRepo", org=ORG, name="features", private=True, auto_init=True, default_branch="main")

    def edit(**settings: Any) -> dict[str, Any]:
        agent.op(WRITE, "RepoEdit", **own, **settings)
        return agent.op(READ, "RepoGet", **own)

    try:
        pulls = {"allow_squash_merge": False, "default_merge_style": "rebase"}
        assert edit(**pulls).items() >= pulls.items()
        edit(has_projects=True, projects_mode="repo")
        edit(has_projects=False, has_pull_requests=False)
        found = edit(has_projects=True, has_pull_requests=True)
        assert (found["projects_mode"], found["allow_squash_merge"], found["default_merge_style"]) == ("all", True, "merge")
        assert edit(has_pull_requests=False, **pulls)["has_pull_requests"] is False
        found = edit(allow_squash_merge=False)
        assert (found["has_pull_requests"], found["default_merge_style"]) == (True, "merge")

        # Before the commit below: Gitea changes `updated_at` again some time after a push.
        none = {"allow_merge_update": False, "allow_rebase_update": False}
        for bad, why in [
            (none, "allow_merge_update and allow_rebase_update are both false"),
            ({"allow_merge_update": False, "default_update_style": "merge"}, "default_update_style is 'merge', which"),
        ]:
            _refused(agent, lambda: agent.op(READ, "RepoGet", **own), why, "RepoEdit", **own, description="lost", **bad)

        text = "on: workflow_dispatch\njobs:\n  j:\n    runs-on: nobody\n    steps:\n      - run: 'true'\n"
        agent.op(WRITE, "RepoCreateFile", **own, filepath=".gitea/workflows/w.yml", content=text)
        workflow = own | {"workflow_id": "w.yml"}
        agent.op(WRITE, "ActionsDisableWorkflow", **workflow)
        states = []
        for settings in ({"description": "x"}, {"has_actions": True}):
            edit(**settings)
            states.append(agent.op(READ, "ActionsGetWorkflow", **workflow)["state"])
        assert states == ["disabled_manually", "active"]

        # Whether this fits, only the settings that Gitea has can tell.
        with pytest.raises(ToolError, match="(?s)API 400 PATCH .*Gitea may have applied a part of this change"):
            edit(description="kept", allow_merge_update=False)
        found = agent.op(READ, "RepoGet", **own)
        assert (found["description"], found["allow_merge_update"]) == ("kept", True)
        rebase = {"allow_merge_update": False, "default_update_style": "rebase"}
        assert edit(**rebase).items() >= rebase.items()
        assert edit(has_pull_requests=False, **none)["has_pull_requests"] is False
    finally:
        agent.op("gitea_delete", "RepoDelete", **own)


def test_the_default_branch_of_an_empty_repository(agent: AgentSimulator) -> None:
    empty = {"owner": ORG, "repo": "empty"}
    agent.op(WRITE, "CreateOrgRepo", org=ORG, name="empty", private=True)
    try:
        agent.op(WRITE, "RepoEdit", **empty, default_branch="trunk")
        assert agent.op(READ, "RepoGet", **empty)["default_branch"] == "trunk"
    finally:
        agent.op("gitea_delete", "RepoDelete", **empty)


def test_the_settings_of_a_mirror(agent: AgentSimulator) -> None:
    """The container mirrors a repository of its own."""
    name = f"{ORG}-source"
    source = {"owner": ADMIN_USER, "repo": name}
    agent.op(WRITE, "CreateCurrentUserRepo", name=name, private=False, auto_init=True)
    mirror = {"owner": ORG, "repo": "mirror"}
    try:
        agent.op(
            "gitea_execute", "RepoMigrate",
            clone_addr=f"http://localhost:3000/{ADMIN_USER}/{name}.git", repo_owner=ORG, repo_name="mirror",
            mirror=True, private=True,
        )
        agent.op(WRITE, "RepoEdit", **mirror, mirror_interval="9h0m0s")
        assert agent.op(READ, "RepoGet", **mirror)["mirror_interval"] == "9h0m0s"
        agent.op("gitea_delete", "RepoDelete", **mirror)
    finally:
        agent.op("gitea_delete", "RepoDelete", **source)


# -- Reviewers --


def test_reviewers(agent: AgentSimulator, gitea_instance: str) -> None:
    of_a_user = {"owner": ADMIN_USER, "repo": f"{ORG}-reviewers"}
    stranger = f"{ORG}-stranger"
    teams = {"team_reviewers": ["Owners"]}

    def new(repo: dict[str, str], head: str) -> dict[str, Any]:
        agent.op(WRITE, "RepoCreateFile", **repo, filepath=head, content="x", new_branch=head)
        return repo | {"title": "r", "head": head, "base": "main", "body": BRIEF}

    def pulls(repo: dict[str, str]) -> list[dict[str, Any]]:
        return agent.op(READ, "RepoListPullRequests", **repo, state="all", brief=False)

    def asked(repo: dict[str, str], index: int) -> tuple[list[str], list[str]]:
        found = agent.op(READ, "RepoGetPullRequest", **repo, index=index)
        users, teams = found["requested_reviewers"] or [], found["requested_reviewers_teams"] or []
        return [user["login"] for user in users], [team["name"] for team in teams]

    with ExitStack() as cleanup:
        agent.op(WRITE, "CreateCurrentUserRepo", name=of_a_user["repo"], private=True, auto_init=True, default_branch="main")
        cleanup.callback(agent.op, "gitea_delete", "RepoDelete", **of_a_user)
        agent.op(
            ADMIN, "AdminCreateUser",
            username=stranger, email=f"{stranger}@test.local", password="Refusals12345", must_change_password=False,
        )
        cleanup.callback(agent.op, ADMIN, "AdminDeleteUser", username=stranger, purge=True)
        token = agent.op(ADMIN, "UserCreateToken", name=ORG, scopes=["write:repository", "write:issue"])
        cleanup.callback(agent.op, ADMIN, "UserDeleteAccessToken", token=ORG)

        # The author and a user who cannot read the repository: what the error and the description say is so.
        for head, reviewer in (("own", ADMIN_USER), ("unseen", stranger)):
            with pytest.raises(ToolError, match="(?s)API 500 POST .*Gitea may have opened the pull request"):
                agent.op(WRITE, "RepoCreatePullRequest", **new(of_a_user, head), reviewers=[reviewer])
            opened = {pull["head"]["ref"]: pull["number"] for pull in pulls(of_a_user)}
            assert asked(of_a_user, opened[head]) == ([], [])
        _refused(
            agent, lambda: asked(of_a_user, opened["own"]), "belongs to a user, who has no teams",
            "RepoCreatePullReviewRequests", **of_a_user, index=opened["own"], **teams,
        )

        agent.op(ADMIN, "RepoAddCollaborator", **REPO, collaborator=stranger, permission="read")
        # This token may not read its user, and needs no such scope.
        limited = Settings(gitea_url=gitea_instance, gitea_token=token["sha1"])
        with agent_session(GiteaClient(settings=limited)) as other:
            pull = other.op(WRITE, "RepoCreatePullRequest", **new(REPO, "reviewed"), reviewers=[stranger], **teams)
            _refused(
                other, lambda: len(pulls(of_a_user)), "belongs to a user, who has no teams",
                "RepoCreatePullRequest", **new(of_a_user, "teams"), **teams,
            )
        assert asked(REPO, pull["number"]) == ([stranger], ["Owners"])


# -- Empty values that Gitea skips --


def test_a_release_and_a_milestone(agent: AgentSimulator) -> None:
    release = REPO | {"id": agent.op(WRITE, "RepoCreateRelease", **REPO, tag_name="v1", name="n", body="b")["id"]}
    milestone = REPO | {"id": str(agent.op(WRITE, "IssueCreateMilestone", **REPO, title="empty")["id"])}

    for name in ("name", "body", "tag_name", "target_commitish"):
        _refused(
            agent, lambda: agent.op(READ, "RepoGetRelease", **release), f"{name} - must not be empty",
            "RepoEditRelease", **release, **{name: ""},
        )
    _refused(
        agent, lambda: agent.op(READ, "IssueGetMilestone", **milestone), "title - must not be empty",
        "IssueEditMilestone", **milestone, title="",
    )
