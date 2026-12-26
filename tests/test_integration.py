"""The operations on a real Gitea, area by area: what one of them does, another one reads back.

Every test makes what it needs and removes it, so it runs alone and in any order.
"""

from __future__ import annotations

import base64
import time
from collections.abc import Iterator
from contextlib import AbstractContextManager, ExitStack
from typing import Any

import pytest
from conftest import (
    ADMIN_USER,
    TEST_GITEA,
    AgentSimulator,
    agent_session,
    file_text,
    merge,
    plant_bare_repo,
    upload_generic_package,
    wait_for_workflow_run,
)
from mcp_plinth import ToolError

from gitea_mcp import GiteaClient, Settings

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("public_allowed")]

READ, WRITE, EXECUTE, DELETE = "gitea_read", "gitea_write", "gitea_execute", "gitea_delete"
ADMIN, ADMIN_READ = "gitea_admin_write", "gitea_admin_read"
BODY = "<brief>b</brief>"
PASSWORD = "Integration12345"
WORKFLOW = """run-name: Say ${{ inputs.greeting }}
on:
  workflow_dispatch:
    inputs:
      greeting:
        default: hello
jobs:
  test:
    runs-on: nobody
    steps:
      - run: echo
"""

Where = dict[str, Any]


def _gitea_error(status: int) -> AbstractContextManager[Any]:
    """The call fails with this status; the words of Gitea are not our contract."""
    return pytest.raises(ToolError, match=f"^API {status} ")


def _new(kind: str) -> str:
    return f"{kind}-{time.time_ns()}"


@pytest.fixture
def cleanup() -> Iterator[ExitStack]:
    with ExitStack() as stack:
        yield stack


def _remove_left(agent: AgentSimulator, group: str, operation: str, **params: Any) -> None:
    """Delete what a failed test has left; one that has passed may have deleted it itself."""
    answer = agent.outcome(group, operation, **params)
    text = answer.content[0].text
    assert not answer.is_error or text.startswith("API 404 "), text


@pytest.fixture
def repo(agent: AgentSimulator, cleanup: ExitStack) -> Where:
    """A public repository of the admin with README.md on main."""
    name = _new("repo")
    agent.op(WRITE, "CreateCurrentUserRepo", name=name, private=False, auto_init=True, default_branch="main")
    where = {"owner": ADMIN_USER, "repo": name}
    cleanup.callback(_remove_left, agent, DELETE, "RepoDelete", **where)
    return where


@pytest.fixture
def org(agent: AgentSimulator, cleanup: ExitStack) -> str:
    name = _new("org")
    agent.op(WRITE, "OrgCreate", username=name, visibility="public")
    cleanup.callback(_remove_left, agent, DELETE, "OrgDelete", org=name)
    return name


@pytest.fixture
def org_repo(agent: AgentSimulator, org: str, cleanup: ExitStack) -> Where:
    agent.op(WRITE, "CreateOrgRepo", org=org, name="inside", private=False, auto_init=True, default_branch="main")
    where = {"owner": org, "repo": "inside"}
    cleanup.callback(agent.op, DELETE, "RepoDelete", **where)
    return where


@pytest.fixture
def user(agent: AgentSimulator, cleanup: ExitStack) -> str:
    """A second user."""
    name = _new("user")
    agent.op(
        ADMIN, "AdminCreateUser",
        username=name, email=f"{name}@test.local", password=PASSWORD, must_change_password=False,
    )
    cleanup.callback(_remove_left, agent, ADMIN, "AdminDeleteUser", username=name, purge=True)
    return name


@pytest.fixture
def other(agent: AgentSimulator, user: str) -> Iterator[AgentSimulator]:
    """The agent of the second user."""
    token = agent.op(ADMIN, "UserCreateToken", username=user, password=PASSWORD, name="t", scopes=["all"])["sha1"]
    settings = Settings(gitea_url=TEST_GITEA["GITEA_URL"], gitea_token=token)
    with agent_session(GiteaClient(settings=settings)) as session:
        yield session


@pytest.fixture
def issue(agent: AgentSimulator, repo: Where) -> Where:
    return repo | {"index": agent.op(WRITE, "IssueCreateIssue", **repo, title="t", body=BODY)["number"]}


@pytest.fixture
def pull(agent: AgentSimulator, repo: Where) -> Where:
    """A pull request from the branch `change`, which adds change.txt."""
    agent.op(WRITE, "RepoCreateFile", **repo, filepath="change.txt", content="x\n", new_branch="change")
    opened = agent.op(WRITE, "RepoCreatePullRequest", **repo, title="t", head="change", base="main", body=BODY)
    return repo | {"index": opened["number"]}


@pytest.fixture
def workflow(agent: AgentSimulator, repo: Where) -> Where:
    """A repository with the workflow test.yml, which no runner takes."""
    agent.op(WRITE, "RepoCreateFile", **repo, filepath=".gitea/workflows/test.yml", content=WORKFLOW)
    return repo


def _names(rows: list[dict[str, Any]], key: str = "name") -> list[Any]:
    return [row[key] for row in rows]


# -- The server and the user of the token --


def test_the_versions(agent: AgentSimulator) -> None:
    result = agent.op("root", "gitea_version")

    assert result["service"]["version"].startswith("28.")
    assert result["mcp"]


def test_the_user_of_the_token(agent: AgentSimulator) -> None:
    assert agent.op(READ, "UserGetCurrent")["login"] == ADMIN_USER
    assert agent.op(READ, "UserGet", username=ADMIN_USER)["login"] == ADMIN_USER
    assert ADMIN_USER in _names(agent.op(READ, "UserSearch", q=ADMIN_USER), "login")


def test_the_settings_of_the_user(agent: AgentSimulator, cleanup: ExitStack) -> None:
    before = agent.op(READ, "GetUserSettings")
    assert "theme" in before
    cleanup.callback(
        agent.op, WRITE, "UpdateUserSettings", full_name=before["full_name"], language=before["language"]
    )
    name = _new("Full Name")

    agent.op(WRITE, "UpdateUserSettings", full_name=name, language="en-US")

    assert agent.op(READ, "GetUserSettings") == before | {"full_name": name, "language": "en-US"}


def test_email_addresses(agent: AgentSimulator, cleanup: ExitStack) -> None:
    address = f"{_new('extra')}@test.local"
    agent.op(WRITE, "UserAddEmail", emails=[address])
    cleanup.callback(_remove_left, agent, DELETE, "UserDeleteEmail", emails=[address])
    assert address in _names(agent.op(READ, "UserListEmails"), "email")
    assert address in _names(agent.op(ADMIN_READ, "AdminGetAllEmails"), "email")
    assert _names(agent.op(ADMIN_READ, "AdminSearchEmails", q=address), "email") == [address]

    agent.op(DELETE, "UserDeleteEmail", emails=[address])
    assert address not in _names(agent.op(READ, "UserListEmails"), "email")


def test_following_and_blocking(agent: AgentSimulator, user: str) -> None:
    following = {"username": ADMIN_USER, "target": user}
    with _gitea_error(404):
        agent.op(READ, "UserCheckFollowing", **following)
    agent.op(WRITE, "UserCurrentPutFollow", username=user)
    agent.op(READ, "UserCheckFollowing", **following)
    assert user in _names(agent.op(READ, "UserListFollowing", username=ADMIN_USER), "login")
    assert _names(agent.op(READ, "UserListFollowers", username=user), "login") == [ADMIN_USER]
    agent.op(DELETE, "UserCurrentDeleteFollow", username=user)
    with _gitea_error(404):
        agent.op(READ, "UserCheckFollowing", **following)

    agent.op(ADMIN, "UserBlockUser", username=user)
    assert user in _names(agent.op(READ, "UserListBlocks"), "login")
    agent.op(ADMIN, "UserUnblockUser", username=user)
    assert user not in _names(agent.op(READ, "UserListBlocks"), "login")


def test_oauth2_applications(agent: AgentSimulator, cleanup: ExitStack) -> None:
    fields = {"redirect_uris": ["https://example.com/callback"]}
    app = {"id": agent.op(ADMIN, "UserCreateOAuth2Application", name="one", **fields)["id"]}
    cleanup.callback(_remove_left, agent, ADMIN, "UserDeleteOAuth2Application", **app)
    assert agent.op(READ, "UserGetOAuth2Application", **app)["name"] == "one"

    agent.op(
        ADMIN, "UserUpdateOAuth2Application",
        **app, **fields, name="two", confidential_client=False, skip_secondary_authorization=False,
    )
    listed = {found["id"]: found["name"] for found in agent.op(READ, "UserListOAuth2Applications")}
    assert listed[app["id"]] == "two"

    agent.op(ADMIN, "UserDeleteOAuth2Application", **app)
    assert app["id"] not in _names(agent.op(READ, "UserListOAuth2Applications"), "id")


def test_keys(agent: AgentSimulator, repo: Where, user: str, ssh_pubkey: str, cleanup: ExitStack) -> None:
    """Gitea takes a key once, so the three owners take turns."""
    own = {"id": agent.op(ADMIN, "UserCurrentPostKey", title=_new("own"), key=ssh_pubkey)["id"]}
    cleanup.callback(_remove_left, agent, ADMIN, "UserCurrentDeleteKey", **own)
    assert own["id"] in _names(agent.op(READ, "UserCurrentListKeys"), "id")
    agent.op(ADMIN, "UserCurrentDeleteKey", **own)
    assert own["id"] not in _names(agent.op(READ, "UserCurrentListKeys"), "id")

    of_user = agent.op(ADMIN, "AdminCreatePublicKey", username=user, title="theirs", key=ssh_pubkey)
    assert _names(agent.op(READ, "UserListKeys", username=user), "id") == [of_user["id"]]
    agent.op(ADMIN, "AdminDeleteUserPublicKey", username=user, id=of_user["id"])
    assert agent.op(READ, "UserListKeys", username=user) == []

    deploy = repo | {"id": agent.op(ADMIN, "RepoCreateKey", **repo, title="deploy", key=ssh_pubkey)["id"]}
    assert agent.op(READ, "RepoGetKey", **deploy)["title"] == "deploy"
    assert _names(agent.op(READ, "RepoListKeys", **repo), "title") == ["deploy"]
    agent.op(ADMIN, "RepoDeleteKey", **deploy)
    assert agent.op(READ, "RepoListKeys", **repo) == []


@pytest.mark.parametrize("read_only", [True, False])
def test_a_deploy_token_is_shown_only_once(agent: AgentSimulator, repo: Where, read_only: bool) -> None:
    made = agent.op(ADMIN, "RepoCreateDeployToken", **repo, title="t", read_only=read_only)
    assert made["token"].startswith("gdt_")

    key = repo | {"id": made["id"]}
    (listed,) = agent.op(READ, "RepoListKeys", **repo)
    for saved in (agent.op(READ, "RepoGetKey", **key), listed):
        assert (saved["key_type"], saved["read_only"]) == ("token", read_only)
        assert saved["fingerprint"] == made["fingerprint"]
        assert not saved.get("token")

    agent.op(ADMIN, "RepoDeleteKey", **key)
    with _gitea_error(404):
        agent.op(READ, "RepoGetKey", **key)
    assert agent.op(READ, "RepoListKeys", **repo) == []


def test_gpg_keys(agent: AgentSimulator) -> None:
    assert agent.op(READ, "UserCurrentListGPGKeys") == []
    with _gitea_error(422):
        agent.op(ADMIN, "UserCurrentPostGPGKey", armored_public_key="not-a-real-key")
    # Gitea deletes a key that is not there with success.
    agent.op(ADMIN, "UserCurrentDeleteGPGKey", id=999999)


def test_the_signing_key_that_the_server_does_not_have(agent: AgentSimulator) -> None:
    with _gitea_error(404):
        agent.text(READ, "GetSigningKey")


def test_markdown_and_templates(agent: AgentSimulator) -> None:
    html = agent.text(READ, "RenderMarkdown", Text="# Hello\n\n**Bold** text")
    assert "<strong>Bold</strong>" in html
    assert ">Hello</h1>" in html

    assert "Python" in agent.op(READ, "ListGitignoresTemplates")
    ignored = agent.op(READ, "GetGitignoreTemplateInfo", name="Python")
    assert (ignored["name"], "__pycache__/" in ignored["source"]) == ("Python", True)
    assert "MIT" in _names(agent.op(READ, "ListLicenseTemplates"), "key")
    license_ = agent.op(READ, "GetLicenseTemplateInfo", name="MIT")
    assert (license_["key"], "MIT License" in license_["body"]) == ("MIT", True)


# -- Repositories --


def test_a_repository(agent: AgentSimulator, repo: Where) -> None:
    full_name = "/".join(repo.values())
    assert agent.op(READ, "RepoGet", **repo)["full_name"] == full_name
    agent.op(WRITE, "RepoEdit", **repo, description="new")

    assert agent.op(READ, "RepoGet", **repo)["description"] == "new"
    assert _names(agent.op(READ, "RepoSearch", q=repo["repo"]), "full_name") == [full_name]
    assert full_name in _names(agent.op(READ, "UserListRepos", username=ADMIN_USER), "full_name")
    assert full_name in _names(agent.op(ADMIN_READ, "AdminListRepos"), "full_name")

    assert agent.op(DELETE, "RepoDelete", **repo) == {"status": "ok"}
    with _gitea_error(404):
        agent.op(READ, "RepoGet", **repo)


def test_what_happened_in_a_repository(agent: AgentSimulator, repo: Where) -> None:
    assert "create_repo" in _names(agent.op(READ, "RepoListActivityFeeds", **repo), "op_type")
    assert sum(_names(agent.op(READ, "UserGetHeatmapData", username=ADMIN_USER), "contributions")) > 0


def test_topics(agent: AgentSimulator, repo: Where) -> None:
    agent.op(WRITE, "RepoUpdateTopics", **repo, topics=["one", "two"])
    agent.op(WRITE, "RepoAddTopic", **repo, topic="three")
    agent.op(DELETE, "RepoDeleteTopic", **repo, topic="one")

    assert sorted(agent.op(READ, "RepoListTopics", **repo)) == ["three", "two"]


def test_stars_and_subscriptions(agent: AgentSimulator, repo: Where) -> None:
    full_name = "/".join(repo.values())

    def listed(operation: str) -> bool:
        return full_name in _names(agent.op(READ, operation), "full_name")

    agent.op(WRITE, "UserCurrentPutStar", **repo)
    assert listed("UserCurrentListStarred")
    agent.op(DELETE, "UserCurrentDeleteStar", **repo)
    assert not listed("UserCurrentListStarred")

    agent.op(WRITE, "UserCurrentPutSubscription", **repo)
    assert listed("UserCurrentListSubscriptions")
    assert _names(agent.op(READ, "RepoListSubscribers", **repo), "login") == [ADMIN_USER]
    agent.op(DELETE, "UserCurrentDeleteSubscription", **repo)
    assert not listed("UserCurrentListSubscriptions")
    assert agent.op(READ, "RepoListSubscribers", **repo) == []


def test_collaborators(agent: AgentSimulator, repo: Where, user: str) -> None:
    collaborator = repo | {"collaborator": user}
    of_owner = agent.op(READ, "RepoGetRepoPermissions", **repo | {"collaborator": ADMIN_USER})
    assert (of_owner["permission"], of_owner["user"]["login"]) == ("owner", ADMIN_USER)
    agent.op(ADMIN, "RepoAddCollaborator", **collaborator, permission="write")

    agent.op(READ, "RepoCheckCollaborator", **collaborator)
    assert _names(agent.op(READ, "RepoListCollaborators", **repo), "login") == [user]
    assert agent.op(READ, "RepoGetRepoPermissions", **collaborator)["permission"] == "write"
    assert user in _names(agent.op(READ, "RepoGetAssignees", **repo), "login")
    assert user in _names(agent.op(READ, "RepoGetReviewers", **repo), "login")

    agent.op(ADMIN, "RepoDeleteCollaborator", **collaborator)
    with _gitea_error(404):
        agent.op(READ, "RepoCheckCollaborator", **collaborator)


def test_a_fork(agent: AgentSimulator, repo: Where, cleanup: ExitStack) -> None:
    fork = repo | {"repo": f"{repo['repo']}-fork"}
    agent.op(WRITE, "CreateFork", **repo, name=fork["repo"])
    cleanup.callback(agent.op, DELETE, "RepoDelete", **fork)

    assert _names(agent.op(READ, "ListForks", **repo), "full_name") == ["/".join(fork.values())]


def test_a_repository_from_a_template(agent: AgentSimulator, repo: Where, cleanup: ExitStack) -> None:
    agent.op(WRITE, "RepoEdit", **repo, template=True)
    copy = {"owner": ADMIN_USER, "repo": f"{repo['repo']}-copy"}
    # Without one of git_content, topics or labels Gitea answers with 422.
    agent.op(
        WRITE, "GenerateRepo",
        template_owner=repo["owner"], template_repo=repo["repo"], owner=copy["owner"], name=copy["repo"], git_content=True,
    )
    cleanup.callback(agent.op, DELETE, "RepoDelete", **copy)

    assert file_text(agent, **copy, filepath="README.md") == file_text(agent, **repo, filepath="README.md")
    assert agent.op(READ, "RepoGet", **repo)["template"] is True
    agent.op(WRITE, "RepoEdit", **repo, template=False)
    assert agent.op(READ, "RepoGet", **repo)["template"] is False


def test_a_transfer(agent: AgentSimulator, org: str, cleanup: ExitStack) -> None:
    name = _new("moved")
    agent.op(WRITE, "CreateCurrentUserRepo", name=name, private=False)
    agent.op(ADMIN, "RepoTransfer", owner=ADMIN_USER, repo=name, new_owner=org)
    cleanup.callback(agent.op, DELETE, "RepoDelete", owner=org, repo=name)

    assert _names(agent.op(READ, "OrgListRepos", org=org), "full_name") == [f"{org}/{name}"]


# -- Files, branches, commits --


def test_a_file(agent: AgentSimulator, repo: Where) -> None:
    path = repo | {"filepath": "src/hello.py"}
    agent.op(WRITE, "RepoCreateFile", **path, content="one\n", message="add")
    found = agent.op(READ, "RepoGetContents", **path)
    assert (found["name"], file_text(agent, **path)) == ("hello.py", "one\n")

    agent.op(WRITE, "RepoUpdateFile", **path, content="two\n", message="change", sha=found["sha"])
    assert file_text(agent, **path) == "two\n"
    (entry,) = agent.op(READ, "RepoGetDirContents", **repo, filepath="src")
    assert entry["name"] == "hello.py"

    agent.op(DELETE, "RepoDeleteFile", **path, message="remove", sha=entry["sha"])
    with _gitea_error(404):
        agent.op(READ, "RepoGetContents", **path)


def test_branches(agent: AgentSimulator, repo: Where) -> None:
    agent.op(WRITE, "RepoCreateBranch", **repo, new_branch_name="feature/x", old_ref_name="main")
    agent.op(WRITE, "RepoCreateFile", **repo, filepath="new", content="x", message="ahead", branch="feature/x")
    head = agent.op(READ, "RepoGetBranch", **repo, branch="feature/x")["commit"]["id"]

    assert sorted(_names(agent.op(READ, "RepoListBranches", **repo))) == ["feature/x", "main"]
    assert _names(agent.op(READ, "RepoListGitRefs", **repo), "ref") == ["refs/heads/feature/x", "refs/heads/main"]
    compared = agent.op(READ, "RepoCompareDiff", **repo, basehead="main...feature/x")
    assert _names(compared["commits"], "sha") == [head]

    agent.op(DELETE, "RepoDeleteBranch", **repo, branch="feature/x")
    assert _names(agent.op(READ, "RepoListBranches", **repo)) == ["main"]


def test_a_commit(agent: AgentSimulator, repo: Where) -> None:
    agent.op(WRITE, "RepoCreateFile", **repo, filepath="src/a.py", content="a = 1\n", message="add a")
    newest = agent.op(READ, "RepoGetAllCommits", **repo)["items"][0]
    commit = repo | {"sha": newest["sha"]}

    assert newest["message"] == "add a"
    assert agent.op(READ, "RepoGetSingleCommit", **commit)["sha"] == newest["sha"]
    diff = agent.text(READ, "RepoDownloadCommitDiffOrPatch", **commit, diffType="diff")
    assert diff.startswith("diff --git a/src/a.py b/src/a.py")
    tree = agent.op(READ, "GetTree", **commit, recursive=True)["tree"]
    assert _names(tree, "path") == ["README.md", "src", "src/a.py"]
    # A missing note; only git itself can add one.
    with _gitea_error(404):
        agent.op(READ, "RepoGetNote", **commit)


def test_the_languages_of_a_repository(agent: AgentSimulator, repo: Where) -> None:
    assert agent.op(READ, "RepoGetLanguages", **repo) == {}


def test_the_statuses_of_a_commit(agent: AgentSimulator, repo: Where) -> None:
    commit = repo | {"sha": agent.op(READ, "RepoGetBranch", **repo, branch="main")["commit"]["id"]}
    agent.op(WRITE, "RepoCreateStatus", **commit, state="success", context="ci", target_url="https://example.com/1")

    assert _names(agent.op(READ, "RepoListStatuses", **commit), "context") == ["ci"]
    assert agent.op(READ, "RepoGetCombinedStatusByRef", **repo, ref="main")["state"] == "success"


def test_the_protection_of_a_branch(agent: AgentSimulator, repo: Where) -> None:
    rule = repo | {"name": "main"}
    agent.op(ADMIN, "RepoCreateBranchProtection", **repo, rule_name="main")
    assert agent.op(READ, "RepoGetBranchProtection", **rule)["enable_push"] is False

    agent.op(ADMIN, "RepoEditBranchProtection", **rule, enable_push=True)
    (listed,) = agent.op(READ, "RepoListBranchProtection", **repo)
    assert (listed["rule_name"], listed["enable_push"]) == ("main", True)

    agent.op(ADMIN, "RepoDeleteBranchProtection", **rule)
    assert agent.op(READ, "RepoListBranchProtection", **repo) == []


def test_the_protection_of_tags(agent: AgentSimulator, repo: Where) -> None:
    # Gitea refuses a rule without anybody on its lists.
    made = agent.op(ADMIN, "RepoCreateTagProtection", **repo, name_pattern="v*", whitelist_usernames=[ADMIN_USER])
    rule = repo | {"id": made["id"]}
    assert agent.op(READ, "RepoGetTagProtection", **rule)["name_pattern"] == "v*"

    agent.op(ADMIN, "RepoEditTagProtection", **rule, name_pattern="release-*")
    (listed,) = agent.op(READ, "RepoListTagProtection", **repo)
    assert (listed["name_pattern"], listed["whitelist_usernames"]) == ("release-*", [ADMIN_USER])

    agent.op(ADMIN, "RepoDeleteTagProtection", **rule)
    assert agent.op(READ, "RepoListTagProtection", **repo) == []


def test_tags_and_releases(agent: AgentSimulator, repo: Where) -> None:
    agent.op(WRITE, "RepoCreateTag", **repo, tag_name="v1", message="first")
    assert _names(agent.op(READ, "RepoListTags", **repo)) == ["v1"]
    made = agent.op(WRITE, "RepoCreateRelease", **repo, tag_name="v1", name="One", body="old")
    release = repo | {"id": made["id"]}

    agent.op(WRITE, "RepoEditRelease", **release, body="new")
    found = agent.op(READ, "RepoGetRelease", **release)
    assert (found["name"], found["body"]) == ("One", "new")
    assert _names(agent.op(READ, "RepoListReleases", **repo), "id") == [made["id"]]

    agent.op(DELETE, "RepoDeleteRelease", **release)
    with _gitea_error(404):
        agent.op(READ, "RepoGetRelease", **release)
    agent.op(DELETE, "RepoDeleteTag", **repo, tag="v1")
    assert agent.op(READ, "RepoListTags", **repo) == []


def test_a_wiki(agent: AgentSimulator, repo: Where) -> None:
    for title in ("Home", "Other"):
        agent.op(WRITE, "RepoCreateWikiPage", **repo, title=title, content="old\n", message="add")
    agent.op(WRITE, "RepoEditWikiPage", **repo, pageName="Home", title="Home", content="new\n", message="change")
    found = agent.op(READ, "RepoGetWikiPage", **repo, pageName="Home")
    assert (found["title"], base64.b64decode(found["content_base64"])) == ("Home", b"new\n")

    agent.op(DELETE, "RepoDeleteWikiPage", **repo, pageName="Other")
    assert _names(agent.op(READ, "RepoGetWikiPages", **repo), "title") == ["Home"]


# -- Issues --


def test_labels(agent: AgentSimulator, repo: Where) -> None:
    label = repo | {"id": agent.op(WRITE, "IssueCreateLabel", **repo, name="old", color="#d73a4a")["id"]}
    agent.op(WRITE, "IssueEditLabel", **label, name="new", is_archived=False)
    assert _names(agent.op(READ, "IssueListLabels", **repo)) == ["new"]

    agent.op(DELETE, "IssueDeleteLabel", **label)
    assert agent.op(READ, "IssueListLabels", **repo) == []


def test_milestones(agent: AgentSimulator, repo: Where) -> None:
    made = agent.op(WRITE, "IssueCreateMilestone", **repo, title="1.0", description="old")
    milestone = repo | {"id": str(made["id"])}
    agent.op(WRITE, "IssueEditMilestone", **milestone, description="new")
    found = agent.op(READ, "IssueGetMilestone", **milestone)
    assert (found["title"], found["description"]) == ("1.0", "new")
    assert _names(agent.op(READ, "IssueGetMilestonesList", **repo), "title") == ["1.0"]

    agent.op(DELETE, "IssueDeleteMilestone", **milestone)
    assert agent.op(READ, "IssueGetMilestonesList", **repo, state="all") == []


def test_an_issue_and_the_filters_that_find_it(agent: AgentSimulator, repo: Where) -> None:
    label = agent.op(WRITE, "IssueCreateLabel", **repo, name="bug", color="#d73a4a")["id"]
    milestone = agent.op(WRITE, "IssueCreateMilestone", **repo, title="1.0")["id"]
    made = agent.op(WRITE, "IssueCreateIssue", **repo, title="old", body=BODY, labels=[label], milestone=milestone)
    other = agent.op(WRITE, "IssueCreateIssue", **repo, title="other", body=BODY)["number"]
    issue = repo | {"index": made["number"]}

    agent.op(WRITE, "IssueEditIssue", **issue, title="new", assignees=[ADMIN_USER])
    found = agent.op(READ, "IssueGetIssue", **issue)
    assert (found["title"], found["milestone"]["title"]) == ("new", "1.0")

    for filters, numbers in [
        ({}, [other, made["number"]]),
        ({"milestones": "1.0"}, [made["number"]]),
        ({"assigned_by": ADMIN_USER}, [made["number"]]),
    ]:
        assert _names(agent.op(READ, "IssueListIssues", **repo, **filters)["items"], "number") == numbers, filters

    agent.op(WRITE, "IssueEditIssue", **issue, state="closed")
    assert agent.op(READ, "IssueGetIssue", **issue)["state"] == "closed"


def test_the_labels_of_an_issue(agent: AgentSimulator, repo: Where, issue: Where) -> None:
    ids = [agent.op(WRITE, "IssueCreateLabel", **repo, name=name, color="#d73a4a")["id"] for name in ("a", "b", "c")]

    for group, operation, change, left in [
        (WRITE, "IssueAddLabel", {"labels": ids[:2]}, ["a", "b"]),
        (DELETE, "IssueRemoveLabel", {"id": ids[0]}, ["b"]),
        (WRITE, "IssueReplaceLabels", {"labels": ids[1:]}, ["b", "c"]),
        (DELETE, "IssueClearLabels", {}, []),
    ]:
        agent.op(group, operation, **issue, **change)
        assert _names(agent.op(READ, "IssueGetLabels", **issue)) == left, operation


def test_comments(agent: AgentSimulator, repo: Where, issue: Where) -> None:
    ids = [agent.op(WRITE, "IssueCreateComment", **issue, body=body)["id"] for body in ("old", "gone")]
    agent.op(WRITE, "IssueEditComment", **repo, id=ids[0], body="new")
    agent.op(DELETE, "IssueDeleteComment", **repo, id=ids[1])

    for operation, where in [
        ("IssueGetComments", issue), ("IssueGetRepoComments", repo), ("IssueGetCommentsAndTimeline", issue),
    ]:
        assert [(row["id"], row["body"]) for row in agent.op(READ, operation, **where)] == [(ids[0], "new")], operation


def test_reactions(agent: AgentSimulator, repo: Where, issue: Where) -> None:
    comment = repo | {"id": agent.op(WRITE, "IssueCreateComment", **issue, body="c")["id"]}
    for kind, where in (("Issue", issue), ("Comment", comment)):
        agent.op(WRITE, f"IssuePost{kind}Reaction", **where, content="heart")
        assert _names(agent.op(READ, f"IssueGet{kind}Reactions", **where), "content") == ["heart"]
        agent.op(DELETE, f"IssueDelete{kind}Reaction", **where, content="heart")
        assert agent.op(READ, f"IssueGet{kind}Reactions", **where) == []


def test_a_deadline(agent: AgentSimulator, issue: Where) -> None:
    agent.op(WRITE, "IssueEditIssueDeadline", **issue, due_date="2030-12-31T23:59:59Z")
    assert agent.op(READ, "IssueGetIssue", **issue)["due_date"].startswith("2030-12-31")
    agent.op(DELETE, "IssueDeleteIssueDeadline", **issue)
    assert agent.op(READ, "IssueGetIssue", **issue)["due_date"] is None


def test_tracked_time(agent: AgentSimulator, issue: Where) -> None:
    agent.op(WRITE, "IssueAddTime", **issue, time=3600)
    (tracked,) = agent.op(READ, "IssueTrackedTimes", **issue)
    assert tracked["time"] == 3600
    agent.op(DELETE, "IssueDeleteTime", **issue, id=tracked["id"])
    assert agent.op(READ, "IssueTrackedTimes", **issue) == []

    def running() -> bool:
        watches = agent.op(READ, "UserGetStopWatches")
        return (issue["repo"], issue["index"]) in [(w["repo_name"], w["issue_index"]) for w in watches]

    for group, end in ((WRITE, "IssueStopStopWatch"), (DELETE, "IssueDeleteStopWatch")):
        agent.op(WRITE, "IssueStartStopWatch", **issue)
        assert running()
        agent.op(group, end, **issue)
        assert not running()


def test_dependencies(agent: AgentSimulator, repo: Where, issue: Where) -> None:
    first = agent.op(WRITE, "IssueCreateIssue", **repo, title="first", body=BODY)["number"]
    agent.op(WRITE, "IssueCreateIssueDependencies", **issue, body_index=first)
    assert _names(agent.op(READ, "IssueListIssueDependencies", **issue), "number") == [first]
    agent.op(DELETE, "IssueRemoveIssueDependencies", **issue, body_index=first)
    assert agent.op(READ, "IssueListIssueDependencies", **issue) == []


def test_an_issue_is_pinned_and_locked(agent: AgentSimulator, issue: Where) -> None:
    for (group, operation), state in {
        (WRITE, "PinIssue"): (1, False),
        (WRITE, "IssueLockIssue"): (1, True),
        (DELETE, "IssueUnlockIssue"): (1, False),
        (DELETE, "UnpinIssue"): (0, False),
    }.items():
        agent.op(group, operation, **issue)
        found = agent.op(READ, "IssueGetIssue", **issue)
        assert (found["pin_order"], found["is_locked"]) == state, operation


def test_subscriptions_to_an_issue(agent: AgentSimulator, issue: Where, user: str) -> None:
    agent.op(WRITE, "IssueAddSubscription", **issue, user=user)
    assert user in _names(agent.op(READ, "IssueSubscriptions", **issue), "login")
    agent.op(DELETE, "IssueDeleteSubscription", **issue, user=user)
    assert user not in _names(agent.op(READ, "IssueSubscriptions", **issue), "login")


def test_a_user_without_notifications(repo: Where, other: AgentSimulator) -> None:
    assert other.op(READ, "NotifyNewAvailable") == {"new": 0}
    for operation, where in (("List", {}), ("RepoList", repo)):
        assert other.op(READ, f"NotifyGet{operation}", **where) == []
        assert other.op(WRITE, f"NotifyRead{operation}", **where) == []
    for group, operation in ((READ, "NotifyGetThread"), (WRITE, "NotifyReadThread")):
        with _gitea_error(404):
            other.op(group, operation, id=999999)


def test_notifications(agent: AgentSimulator, repo: Where, other: AgentSimulator) -> None:
    """Gitea does not notify a user of what they did, so another one opens the issues."""

    def notified() -> dict[str, Any]:
        title = other.op(WRITE, "IssueCreateIssue", **repo, title=_new("news"), body=f"{BODY} @{ADMIN_USER}")["title"]
        deadline = time.monotonic() + 30
        while True:
            for thread in agent.op(READ, "NotifyGetRepoList", **repo):
                if thread["subject_title"] == title:
                    return thread
            assert time.monotonic() < deadline, "no notification"
            time.sleep(0.2)

    for operation, where in (("NotifyReadRepoList", repo), ("NotifyReadList", {})):
        thread = {"id": notified()["id"]}
        assert agent.op(READ, "NotifyNewAvailable")["new"] > 0
        assert thread["id"] in _names(agent.op(READ, "NotifyGetList"), "id")
        assert thread["id"] in _names(agent.op(WRITE, operation, **where), "id")
        assert agent.op(READ, "NotifyGetThread", **thread)["unread"] is False
        assert agent.op(READ, "NotifyGetRepoList", **repo) == []

    unread = {"id": notified()["id"]}
    agent.op(WRITE, "NotifyReadThread", **unread)
    assert agent.op(READ, "NotifyGetThread", **unread)["unread"] is False


# -- Pull requests --


def test_a_pull_request(agent: AgentSimulator, repo: Where, pull: Where) -> None:
    agent.op(WRITE, "RepoEditPullRequest", **pull, title="new")
    found = agent.op(READ, "RepoGetPullRequest", **pull)
    assert (found["title"], found["head"]["ref"]) == ("new", "change")
    assert _names(agent.op(READ, "RepoListPullRequests", **repo, state="open"), "number") == [pull["index"]]
    assert _names(agent.op(READ, "RepoGetPullRequestFiles", **pull), "filename") == ["change.txt"]
    assert _names(agent.op(READ, "RepoGetPullRequestCommits", **pull), "sha") == [found["head"]["sha"]]
    diff = agent.text(READ, "RepoDownloadPullDiffOrPatch", **pull, diffType="diff")
    assert diff.startswith("diff --git a/change.txt b/change.txt")

    assert merge(agent, EXECUTE, "RepoMergePullRequest", **pull, delete_branch_after_merge=True) is None

    assert agent.op(READ, "RepoGetPullRequest", **pull)["merged"] is True
    assert file_text(agent, **repo, filepath="change.txt") == "x\n"
    assert _names(agent.op(READ, "RepoListBranches", **repo)) == ["main"]


def test_a_pull_request_takes_in_its_base(agent: AgentSimulator, repo: Where, pull: Where) -> None:
    agent.op(WRITE, "RepoCreateFile", **repo, filepath="base.txt", content="x", message="ahead", branch="main")
    with _gitea_error(404):
        agent.op(READ, "RepoGetContents", **repo, filepath="base.txt", ref="change")

    agent.op(EXECUTE, "RepoUpdatePullRequest", **pull)

    assert agent.op(READ, "RepoGetContents", **repo, filepath="base.txt", ref="change")["name"] == "base.txt"


def test_reviews(agent: AgentSimulator, pull: Where, user: str) -> None:
    def requested() -> list[str]:
        return _names(agent.op(READ, "RepoGetPullRequest", **pull)["requested_reviewers"] or [], "login")

    agent.op(WRITE, "RepoCreatePullReviewRequests", **pull, reviewers=[user])
    assert requested() == [user]
    agent.op(DELETE, "RepoDeletePullReviewRequests", **pull, reviewers=[user])
    assert requested() == []

    # A review without `event` waits for its submission.
    made = agent.op(WRITE, "RepoCreatePullReview", **pull, body="old")
    review = pull | {"id": made["id"]}
    assert made["state"] == "PENDING"
    assert agent.op(READ, "RepoGetPullReviewComments", **review) == []
    agent.op(WRITE, "RepoSubmitPullReview", **review, body="new", event="COMMENT")
    direct = agent.op(WRITE, "RepoCreatePullReview", **pull, body="at once", event="COMMENT")["id"]
    listed = {row["id"]: (row["state"], row["body"]) for row in agent.op(READ, "RepoListPullReviews", **pull)}
    assert (listed[made["id"]], listed[direct]) == (("COMMENT", "new"), ("COMMENT", "at once"))

    # Only an approval or a request for changes can be dismissed, and nobody gives those to an own pull request.
    with _gitea_error(403):
        agent.op(WRITE, "RepoDismissPullReview", **review, message="m")
    agent.op(DELETE, "RepoDeletePullReview", **review)
    assert made["id"] not in _names(agent.op(READ, "RepoListPullReviews", **pull), "id")


# -- Organizations and teams --


def test_an_organization(agent: AgentSimulator, org: str) -> None:
    agent.op(WRITE, "OrgEdit", org=org, description="new")

    assert agent.op(READ, "OrgGet", org=org)["description"] == "new"
    assert org in _names(agent.op(READ, "OrgListCurrentUserOrgs"))
    assert org in _names(agent.op(READ, "OrgListUserOrgs", username=ADMIN_USER))
    assert org in _names(agent.op(ADMIN_READ, "AdminGetAllOrgs"))

    agent.op(DELETE, "OrgDelete", org=org)
    with _gitea_error(404):
        agent.op(READ, "OrgGet", org=org)


def test_the_labels_of_an_organization(agent: AgentSimulator, org: str) -> None:
    label = {"org": org, "id": agent.op(WRITE, "OrgCreateLabel", org=org, name="old", color="#ff0000")["id"]}
    agent.op(WRITE, "OrgEditLabel", **label, name="new", is_archived=False)
    assert _names(agent.op(READ, "OrgListLabels", org=org)) == ["new"]

    agent.op(DELETE, "OrgDeleteLabel", **label)
    assert agent.op(READ, "OrgListLabels", org=org) == []


def test_a_team(agent: AgentSimulator, org: str, org_repo: Where, user: str) -> None:
    made = agent.op(ADMIN, "OrgCreateTeam", org=org, name="devs", units_map={"repo.code": "write"})
    team = {"id": made["id"]}
    agent.op(ADMIN, "OrgEditTeam", **team, name="devs", description="new")
    assert agent.op(READ, "OrgGetTeam", **team)["description"] == "new"
    assert sorted(_names(agent.op(READ, "OrgListTeams", org=org))) == ["Owners", "devs"]

    agent.op(ADMIN, "OrgAddTeamMember", **team, username=user)
    assert _names(agent.op(READ, "OrgListTeamMembers", **team), "login") == [user]
    agent.op(ADMIN, "OrgRemoveTeamMember", **team, username=user)
    assert agent.op(READ, "OrgListTeamMembers", **team) == []

    of_team = team | {"org": org, "repo": org_repo["repo"]}
    full_name = "/".join(org_repo.values())
    agent.op(ADMIN, "OrgAddTeamRepository", **of_team)
    assert _names(agent.op(READ, "OrgListTeamRepos", **team), "full_name") == [full_name]
    assert agent.op(READ, "OrgListTeamRepo", **of_team)["full_name"] == full_name
    assert sorted(_names(agent.op(READ, "RepoListTeams", **org_repo))) == ["Owners", "devs"]
    agent.op(ADMIN, "OrgRemoveTeamRepository", **of_team)
    assert agent.op(READ, "OrgListTeamRepos", **team) == []

    agent.op(ADMIN, "OrgDeleteTeam", **team)
    assert _names(agent.op(READ, "OrgListTeams", org=org)) == ["Owners"]


def test_a_repository_of_a_user_has_no_teams(agent: AgentSimulator, repo: Where) -> None:
    with _gitea_error(405):
        agent.op(READ, "RepoListTeams", **repo)


def test_members(agent: AgentSimulator, org: str, user: str) -> None:
    (owners,) = agent.op(READ, "OrgListTeams", org=org)
    assert owners["id"] in _names(agent.op(READ, "UserListTeams"), "id")
    agent.op(ADMIN, "OrgAddTeamMember", id=owners["id"], username=user)
    member = {"org": org, "username": user}
    agent.op(READ, "OrgIsMember", **member)
    assert sorted(_names(agent.op(READ, "OrgListMembers", org=org), "login")) == sorted([ADMIN_USER, user])

    agent.op(ADMIN, "OrgDeleteMember", **member)
    with _gitea_error(404):
        agent.op(READ, "OrgIsMember", **member)


def test_public_members(agent: AgentSimulator, org: str) -> None:
    member = {"org": org, "username": ADMIN_USER}
    agent.op(WRITE, "OrgPublicizeMember", **member)
    agent.op(READ, "OrgIsPublicMember", **member)
    assert _names(agent.op(READ, "OrgListPublicMembers", org=org), "login") == [ADMIN_USER]

    agent.op(DELETE, "OrgConcealMember", **member)
    with _gitea_error(404):
        agent.op(READ, "OrgIsPublicMember", **member)


# -- What repositories, organizations and users have alike --


@pytest.fixture(params=["Repo", "Org", "User"])
def level(request: pytest.FixtureRequest) -> tuple[str, Where]:
    """The word for the level in the names of the operations, and the inputs that lead to it."""
    if request.param == "User":
        return "User", {}
    return request.param, request.getfixturevalue("repo") if request.param == "Repo" else {"org": request.getfixturevalue("org")}


def test_webhooks(agent: AgentSimulator, level: tuple[str, Where]) -> None:
    kind, where = level
    config = {"url": "https://hook.test", "content_type": "json"}
    hook = where | {"id": agent.op(ADMIN, f"{kind}CreateHook", **where, type="gitea", config=config, events=["push"])["id"]}
    try:
        edit = {"events": ["push", "repository"], "branch_filter": "", "authorization_header": ""}
        agent.op(ADMIN, f"{kind}EditHook", **hook, **edit)
        listed = {row["id"]: sorted(row["events"]) for row in agent.op(READ, f"{kind}ListHooks", **where)}
        assert listed[hook["id"]] == ["push", "repository"]
        if kind == "Repo":
            # It only queues the delivery, so an address that nobody has is a success too.
            agent.op(EXECUTE, "RepoTestHook", **hook)
    finally:
        agent.op(ADMIN, f"{kind}DeleteHook", **hook)
    assert hook["id"] not in _names(agent.op(READ, f"{kind}ListHooks", **where), "id")


def test_the_variables_of_actions(agent: AgentSimulator, level: tuple[str, Where], cleanup: ExitStack) -> None:
    kind, where = level
    variable = where | {"variablename": f"TEST_{time.time_ns()}"}

    def listed() -> list[str]:
        rows = agent.op(READ, f"Get{kind}VariablesList", **where)
        return [row["data"] for row in rows if row["name"] == variable["variablename"]]

    agent.op(WRITE, f"Create{kind}Variable", **variable, value="old")
    cleanup.callback(_remove_left, agent, DELETE, f"Delete{kind}Variable", **variable)
    assert agent.op(READ, f"Get{kind}Variable", **variable)["data"] == "old"

    agent.op(WRITE, f"Update{kind}Variable", **variable, value="new", description="")
    assert listed() == ["new"]
    agent.op(DELETE, f"Delete{kind}Variable", **variable)
    assert listed() == []


def test_the_secrets_of_actions(agent: AgentSimulator, level: tuple[str, Where], cleanup: ExitStack) -> None:
    kind, where = level
    secret = where | {"secretname": "TEST_SECRET"}

    def names() -> list[str]:
        return _names(agent.op(READ, f"{kind}ListActionsSecrets", **where))

    agent.op(WRITE, f"Update{kind}Secret", **secret, data="s", description="")
    cleanup.callback(_remove_left, agent, DELETE, f"Delete{kind}Secret", **secret)
    # Gitea does not list the secrets of a user.
    assert kind == "User" or names() == ["TEST_SECRET"]
    agent.op(DELETE, f"Delete{kind}Secret", **secret)
    assert kind == "User" or names() == []
    with _gitea_error(404):
        agent.op(DELETE, f"Delete{kind}Secret", **secret)


def test_runners(agent: AgentSimulator, level: tuple[str, Where]) -> None:
    """Without a runner; test_lists_on_gitea.py lists some."""
    kind, where = level
    # Those of the user of the token are shared by all tests.
    assert kind == "User" or agent.op(READ, f"Get{kind}Runners", **where) == []
    assert agent.op(ADMIN, f"{kind}CreateRunnerRegistrationToken", **where)["token"]
    with _gitea_error(404):
        agent.op(READ, f"Get{kind}Runner", **where, runner_id=99999)
    with _gitea_error(404):
        agent.op(ADMIN, f"Delete{kind}Runner", **where, runner_id=99999)


def test_runners_of_the_server(agent: AgentSimulator) -> None:
    assert agent.op(ADMIN, "AdminCreateRunnerRegistrationToken")["token"]
    with _gitea_error(404):
        agent.op(ADMIN_READ, "GetAdminRunner", runner_id=99999)
    with _gitea_error(404):
        agent.op(ADMIN, "DeleteAdminRunner", runner_id=99999)


# -- Projects --


@pytest.mark.parametrize("scope", ["Repo", "Org", "UserCurrent"])
def test_a_project(
    agent: AgentSimulator, repo: Where, org: str, org_repo: Where, cleanup: ExitStack, scope: str
) -> None:
    own, foreign = (org_repo, repo) if scope == "Org" else (repo, org_repo)
    where = {"Repo": repo, "Org": {"org": org}, "UserCurrent": {}}[scope]

    # The foreign issue comes first, so the id of the other one is not its number.
    outside, inside = (agent.op(WRITE, "IssueCreateIssue", **place, title="t", body=BODY) for place in (foreign, own))
    issue = {"issue_id": inside["id"]}

    made = agent.op(
        WRITE, f"{scope}CreateProject", **where, title="old", description="old",
        card_type="images_and_text", template_type="none",
    )
    project = where | {"id": made["id"]}
    cleanup.callback(_remove_left, agent, DELETE, f"{scope}DeleteProject", **project)

    def saved(*fields: str) -> list[Any]:
        found = agent.op(READ, f"{scope}GetProject", **project)
        return [found[field] for field in fields]

    def listed(**filters: Any) -> bool:
        return made["id"] in _names(agent.op(READ, f"{scope}ListProjects", **where, **filters), "id")

    def columns() -> list[tuple[int, int]]:
        """The ids, each with its place."""
        return [(row["id"], row["sorting"]) for row in agent.op(READ, f"{scope}ListProjectColumns", **project)]

    def defaults() -> list[int]:
        return [row["id"] for row in agent.op(READ, f"{scope}ListProjectColumns", **project) if row["default"]]

    def issues(column: int) -> list[int]:
        return _names(agent.op(READ, f"{scope}ListProjectColumnIssues", **project, column_id=column), "id")

    fields = ("title", "description", "card_type", "template_type", "state")
    assert saved(*fields) == ["old", "old", "images_and_text", "none", "open"]
    assert listed()
    if scope != "Repo":
        assert made["id"] in _names(agent.op(READ, "UserListProjects", username=org if scope == "Org" else ADMIN_USER), "id")
    agent.op(WRITE, f"{scope}EditProject", **project, title="new", description="", card_type="text_only")
    assert saved(*fields[:3]) == ["new", "", "text_only"]

    todo, done, spare = (
        agent.op(WRITE, f"{scope}CreateProjectColumn", **project, title=title, color="#FF0000")["id"]
        for title in ("To do", "Done", "Spare")
    )
    for edit in ({"sorting": 7}, {"title": "Queued", "color": "", "sorting": 0}):
        agent.op(WRITE, f"{scope}EditProjectColumn", **project, column_id=todo, **edit)
        found = agent.op(READ, f"{scope}GetProjectColumn", **project, column_id=todo)
        assert {name: found.get(name, "") for name in edit} == edit

    order = [(done, 0), (todo, 1), (spare, 2)]
    agent.op(WRITE, f"{scope}MoveProjectColumns", **project, column_ids=[done, todo, spare])
    assert columns() == order
    with _gitea_error(422):
        agent.op(WRITE, f"{scope}MoveProjectColumns", **project, column_ids=[todo])
    assert columns() == order
    agent.op(WRITE, f"{scope}SetDefaultProjectColumn", **project, column_id=done)
    assert defaults() == [done]

    agent.op(WRITE, f"{scope}AddIssueToProjectColumn", **project, column_id=todo, **issue)
    with _gitea_error(404 if scope == "Repo" else 403):
        agent.op(WRITE, f"{scope}AddIssueToProjectColumn", **project, column_id=todo, issue_id=outside["id"])
    assert (issues(todo), saved("num_issues")) == ([inside["id"]], [1])
    (row,) = agent.op(READ, f"{scope}ListProjectColumnIssues", **project, column_id=todo)
    assert (row["repo"], row["number"], row["brief"]) == (f"{own['owner']}/{own['repo']}", inside["number"], "b")
    agent.op(WRITE, f"{scope}MoveProjectIssue", **project, **issue, column_id=done, sorting=0)
    assert (issues(todo), issues(done)) == ([], [inside["id"]])
    with _gitea_error(404):
        agent.op(DELETE, f"{scope}RemoveIssueFromProjectColumn", **project, column_id=todo, **issue)
    assert (issues(done), saved("num_issues")) == ([inside["id"]], [1])

    agent.op(WRITE, f"{scope}EditProject", **project, state="closed")
    assert (saved("state"), listed(), listed(state="closed")) == (["closed"], False, True)
    with _gitea_error(403):
        agent.op(WRITE, f"{scope}CreateProjectColumn", **project, title="Rejected")
    with _gitea_error(403):
        agent.op(WRITE, f"{scope}MoveProjectIssue", **project, **issue, column_id=todo)
    assert (columns(), issues(done)) == (order, [inside["id"]])
    agent.op(WRITE, f"{scope}EditProject", **project, state="open")

    agent.op(DELETE, f"{scope}RemoveIssueFromProjectColumn", **project, column_id=done, **issue)
    assert (issues(done), saved("num_issues")) == ([], [0])
    agent.op(DELETE, f"{scope}DeleteProjectColumn", **project, column_id=spare)
    with _gitea_error(422):
        agent.op(DELETE, f"{scope}DeleteProjectColumn", **project, column_id=done)
    assert (columns(), defaults()) == (order[:2], [done])

    # The project takes no issue with it.
    agent.op(WRITE, f"{scope}AddIssueToProjectColumn", **project, column_id=done, **issue)
    agent.op(DELETE, f"{scope}DeleteProject", **project)
    assert not listed(state="all")
    with _gitea_error(404):
        saved()
    assert agent.op(READ, "IssueGetIssue", **own, index=inside["number"])["id"] == inside["id"]


# -- CI --


def _dispatch(agent: AgentSimulator, repo: Where) -> Where:
    seen = _names(agent.op(READ, "GetWorkflowRuns", **repo)["items"], "id")
    agent.op(EXECUTE, "ActionsDispatchWorkflow", **repo, workflow_id="test.yml", ref="main", inputs={"greeting": "hi"})
    return repo | {"run": wait_for_workflow_run(agent, seen, **repo)["id"]}


def test_a_workflow_and_its_run(agent: AgentSimulator, workflow: Where) -> None:
    listed = agent.op(READ, "ActionsListRepositoryWorkflows", **workflow)["workflows"]
    assert _names(listed, "path") == [".gitea/workflows/test.yml"]
    found = agent.op(READ, "ActionsGetWorkflow", **workflow, workflow_id="test.yml")
    assert (found["path"], found["state"]) == (".gitea/workflows/test.yml", "active")

    run = _dispatch(agent, workflow)

    found = agent.op(READ, "GetWorkflowRun", **run)
    assert {name: found[name] for name in ("id", "display_title", "event", "path", "status")} == {
        "id": run["run"], "display_title": "Say hi", "event": "workflow_dispatch",
        "path": "test.yml@refs/heads/main", "status": "queued",
    }
    (job,) = agent.op(READ, "ListWorkflowRunJobs", **run)
    of_job = workflow | {"job_id": job["id"]}
    found = agent.op(READ, "GetWorkflowJob", **of_job)
    assert (found["id"], found["name"], found["run_id"]) == (job["id"], "test", run["run"])
    # There is no log before a runner takes the job.
    with _gitea_error(404):
        agent.text(READ, "DownloadActionsRunJobLogs", **of_job)
    with _gitea_error(404):
        agent.op(READ, "GetWorkflowRunLogs", **run)


@pytest.mark.parametrize("operation", ["CancelWorkflowRun", "ForceCancelWorkflowRun"])
def test_a_cancelled_run(agent: AgentSimulator, workflow: Where, operation: str) -> None:
    run = _dispatch(agent, workflow)
    (job,) = agent.op(READ, "ListWorkflowRunJobs", **run)

    answer = agent.op(EXECUTE, operation, **run)

    (job_then,) = agent.op(READ, "ListWorkflowRunJobs", **run)
    for id_, row in ((run["run"], answer), (run["run"], agent.op(READ, "GetWorkflowRun", **run)), (job["id"], job_then)):
        assert (row["id"], row["status"], row["conclusion"]) == (id_, "completed", "cancelled")
    for late in ("CancelWorkflowRun", "ForceCancelWorkflowRun", "ApproveWorkflowRun"):
        with _gitea_error(409):
            agent.op(EXECUTE, late, **run)


# -- Packages --


def test_a_package(agent: AgentSimulator, cleanup: ExitStack) -> None:
    prefix = _new("pkg")
    kept, other = ({"owner": ADMIN_USER, "type": "generic", "name": f"{prefix}-{x}", "version": "1.0"} for x in "ab")
    for package in (kept, other):
        upload_generic_package(package["name"], package["version"], "hello.txt", b"hello")
        cleanup.callback(_remove_left, agent, DELETE, "DeletePackageVersion", **package)

    def found(**filters: str) -> list[str]:
        rows = agent.op(ADMIN_READ, "AdminListPackages", **filters)
        assert {row["version"] for row in rows} <= {"1.0"}
        return sorted(_names(rows))

    assert agent.op(READ, "GetPackage", **kept)["version"] == "1.0"
    assert _names(agent.op(READ, "ListPackageFiles", **kept)) == ["hello.txt"]
    assert {kept["name"], other["name"]} <= set(_names(agent.op(READ, "ListPackages", owner=ADMIN_USER)))
    versions = agent.op(READ, "ListPackageVersions", owner=ADMIN_USER, type="generic", name=kept["name"])
    assert _names(versions, "version") == ["1.0"]
    assert found(q=prefix, type="generic") == [kept["name"], other["name"]]
    assert (found(q=kept["name"]), found(q=prefix, type="npm")) == ([kept["name"]], [])

    for package in (other, kept):
        agent.op(DELETE, "DeletePackageVersion", **package)
        with _gitea_error(404):
            agent.op(READ, "GetPackage", **package)
        assert package["name"] not in found(q=prefix)


# -- The instance --


def test_users_as_the_admin_makes_them(agent: AgentSimulator, user: str, cleanup: ExitStack) -> None:
    def names() -> list[str]:
        return _names(agent.op(ADMIN_READ, "AdminSearchUsers", q=user), "login")

    assert names() == [user]
    agent.op(ADMIN, "AdminEditUser", username=user, full_name="Full Name", login_name="login")
    found = agent.op(READ, "UserGet", username=user)
    assert (found["full_name"], found["login_name"]) == ("Full Name", "login")

    renamed = {"username": f"{user}-new"}
    agent.op(ADMIN, "AdminRenameUser", username=user, new_username=renamed["username"])
    cleanup.callback(_remove_left, agent, ADMIN, "AdminDeleteUser", **renamed, purge=True)
    assert names() == [renamed["username"]]

    agent.op(ADMIN, "AdminDeleteUser", **renamed, purge=True)
    with _gitea_error(404):
        agent.op(READ, "UserGet", **renamed)


def test_what_the_admin_makes_for_a_user(agent: AgentSimulator, user: str, cleanup: ExitStack) -> None:
    agent.op(ADMIN, "AdminCreateRepo", username=user, name="made", private=False)
    cleanup.callback(agent.op, DELETE, "RepoDelete", owner=user, repo="made")
    org = f"{user}-org"
    # `username` is the owner in the path, `body_username` the name of the organization.
    agent.op(ADMIN, "AdminCreateOrg", username=user, body_username=org, visibility="public")
    cleanup.callback(agent.op, DELETE, "OrgDelete", org=org)

    assert agent.op(READ, "RepoGet", owner=user, repo="made")["owner"]["login"] == user
    assert _names(agent.op(READ, "OrgListMembers", org=org), "login") == [user]


def test_unadopted_repositories(agent: AgentSimulator, cleanup: ExitStack) -> None:
    prefix = _new("unadopted")
    adopted, dropped = ({"owner": ADMIN_USER, "repo": f"{prefix}-{name}"} for name in ("adopted", "dropped"))

    def unadopted(pattern: str) -> list[str]:
        return sorted(agent.op(ADMIN_READ, "AdminUnadoptedList", query=f"{ADMIN_USER}/{prefix}-{pattern}"))

    def remove(where: Where) -> None:
        """In whatever form the test leaves it: on the disk only, adopted, or gone."""
        if unadopted(where["repo"].removeprefix(f"{prefix}-")):
            agent.op(ADMIN, "AdminDeleteUnadoptedRepository", **where)
        elif agent.op(READ, "RepoSearch", q=where["repo"]):
            agent.op(DELETE, "RepoDelete", **where)

    for where in (adopted, dropped):
        plant_bare_repo(ADMIN_USER, where["repo"])
        cleanup.callback(remove, where)
    assert unadopted("*") == ["/".join(adopted.values()), "/".join(dropped.values())]
    assert unadopted("ad*") == ["/".join(adopted.values())]

    assert agent.op(ADMIN, "AdminAdoptRepository", **adopted) == {"status": "ok"}
    assert agent.op(ADMIN, "AdminDeleteUnadoptedRepository", **dropped) == {"status": "ok"}

    assert unadopted("*") == []
    assert agent.op(READ, "RepoGet", **adopted)["name"] == adopted["repo"]
    for operation in ("AdminAdoptRepository", "AdminDeleteUnadoptedRepository"):
        with _gitea_error(404):
            agent.op(ADMIN, operation, **dropped)


def test_cron_jobs(agent: AgentSimulator) -> None:
    def runs() -> int:
        return next(job["exec_times"] for job in agent.op(ADMIN_READ, "AdminCronList") if job["name"] == "update_mirrors")

    before = runs()
    agent.op(ADMIN, "AdminCronRun", task="update_mirrors")
    deadline = time.monotonic() + 20
    while runs() == before:
        assert time.monotonic() < deadline, "the job has not run"
        time.sleep(0.2)
