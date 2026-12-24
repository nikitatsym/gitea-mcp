"""Webhooks, deploy keys and tokens on a real Gitea: what is made, and what it opens."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Iterator
from contextlib import ExitStack
from typing import Any

import httpx2
import pytest
from conftest import ADMIN_USER, TEST_GITEA, TESTS_DIR, AgentSimulator, agent_session
from mcp_plinth import ToolError

from gitea_mcp import GiteaClient, Settings

pytestmark = pytest.mark.integration

READ, WRITE, ADMIN = "gitea_read", "gitea_write", "gitea_admin_write"
NAME = f"access-{time.time_ns()}"
REPO = {"owner": ADMIN_USER, "repo": NAME}
OTHER, PASSWORD = f"{NAME}-user", "Access-12345"


@pytest.fixture(scope="module", autouse=True)
def world(agent: AgentSimulator) -> Iterator[None]:
    with ExitStack() as cleanup:
        agent.op(WRITE, "CreateCurrentUserRepo", name=NAME, private=True, auto_init=True, default_branch="main")
        cleanup.callback(agent.op, "gitea_delete", "RepoDelete", **REPO)
        agent.op(WRITE, "OrgCreate", username=f"{NAME}-org", visibility="private")
        cleanup.callback(agent.op, "gitea_delete", "OrgDelete", org=f"{NAME}-org")
        agent.op(
            ADMIN, "AdminCreateUser",
            username=OTHER, email=f"{OTHER}@access.test", password=PASSWORD, must_change_password=False,
        )
        cleanup.callback(agent.op, ADMIN, "AdminDeleteUser", username=OTHER, purge=True)
        yield


@pytest.mark.parametrize(
    ("level", "where", "group"),
    [
        ("Repo", REPO, READ),
        ("Org", {"org": f"{NAME}-org"}, READ),
        ("User", {}, READ),
        ("Admin", {}, "gitea_admin_read"),
    ],
)
def test_a_webhook_is_on_unless_it_is_asked_to_be_off(agent: AgentSimulator, level: str, where, group: str) -> None:
    asked = {"type": "gitea", "config": {"url": "https://hook.test", "content_type": "json"}, "events": ["release"]}
    extra = {"name": "n", "branch_filter": "main", "authorization_header": "Bearer x"}
    for given, active in [({}, True), ({"active": False} | extra, False)]:
        hook = where | {"id": agent.op(ADMIN, f"{level}CreateHook", **where, **asked, **given)["id"]}
        try:
            found = agent.op(group, f"{level}GetHook", **hook)
        finally:
            agent.op(ADMIN, f"{level}DeleteHook", **hook)
        assert (found["active"], found["type"], found["events"]) == (active, "gitea", ["release"])
        assert found["config"] == asked["config"]
        assert (found["name"], found["branch_filter"]) == (("n", "main") if given else ("", ""))


def test_a_webhook_of_the_instance_is_a_default_one_or_fires_everywhere(agent: AgentSimulator) -> None:
    config = {"url": "https://hook.test", "content_type": "json"}
    for of, kind in [({}, "default"), ({"is_system_webhook": "true"}, "system")]:
        id_ = agent.op(ADMIN, "AdminCreateHook", type="gitea", config=config | of, events=["push"])["id"]
        listed = {
            type_: id_ in [hook["id"] for hook in agent.op("gitea_admin_read", "AdminListHooks", type=type_)]
            for type_ in ("default", "system")
        }
        agent.op(ADMIN, "AdminDeleteHook", id=id_)
        assert listed == {"default": kind == "default", "system": kind == "system"}


PUSH = """set -e
cd "$(mktemp -d)"
cat > key; chmod 600 key
export GIT_TERMINAL_PROMPT=0
export GIT_SSH_COMMAND="ssh -i $PWD/key -o IdentitiesOnly=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null"
git clone -q "$1" work; cd work; echo cloned
git -c user.name=t -c user.email=t@access.test commit -q --allow-empty -m x
git push -q origin "HEAD:refs/heads/$2"
"""


def _push(agent: AgentSimulator, url: str, branch: str, key: str = "") -> bool:
    """Clone and push with git in the container; whether the branch is there then."""
    compose = ["docker", "compose", "-f", str(TESTS_DIR / "docker-compose.yml"), "exec", "-T", "-u", "git", "gitea"]
    command = [*compose, "sh", "-c", PUSH, "push", url, branch]
    done = subprocess.run(command, input=key, capture_output=True, text=True, check=False)
    assert "cloned" in done.stdout, done.stderr
    refs = {ref["ref"] for ref in agent.op(READ, "RepoListGitRefs", **REPO)}
    assert (f"refs/heads/{branch}" in refs) == (done.returncode == 0), done.stderr
    return done.returncode == 0


@pytest.mark.parametrize(("given", "pushes"), [({}, False), ({"read_only": True}, False), ({"read_only": False}, True)])
def test_a_deploy_key_and_a_token_push_only_if_they_are_asked_to(agent, tmp_path, given, pushes) -> None:
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", tmp_path / "key"], check=True)
    public, private = ((tmp_path / name).read_text() for name in ("key.pub", "key"))
    key = agent.op(ADMIN, "RepoCreateKey", **REPO, title=f"key {given}", key=public, **given)
    token = agent.op(ADMIN, "RepoCreateDeployToken", **REPO, title=f"token {given}", **given)

    saved = {k["id"]: (k["key_type"], k["read_only"]) for k in agent.op(READ, "RepoListKeys", **REPO)}
    assert (saved[key["id"]], saved[token["id"]]) == (("ssh", not pushes), ("token", not pushes))
    branch = f"by-{len(given)}-{pushes}"
    assert _push(agent, f"ssh://git@localhost/{ADMIN_USER}/{NAME}.git", f"{branch}-key", private) == pushes
    url = f"http://deploy:{token['token']}@localhost:3000/{ADMIN_USER}/{NAME}.git"
    assert _push(agent, url, f"{branch}-token") == pushes


def _login(token: str) -> str:
    """Whose token it is, or "" if Gitea does not take it."""
    answer = httpx2.get(f"{TEST_GITEA['GITEA_URL']}/api/v1/user", headers={"Authorization": f"token {token}"})
    return answer.json()["login"] if answer.is_success else ""


@pytest.mark.parametrize(
    ("whose", "login"),
    [({}, ADMIN_USER), ({"username": OTHER, "password": PASSWORD}, OTHER), ({"username": OTHER}, OTHER)],
)
def test_the_life_of_an_access_token(agent: AgentSimulator, whose: dict[str, Any], login: str) -> None:
    """By the token of the server for its own user, by a password, and by an admin's token for another user."""
    names = [f"{NAME}-{i}" for i in range(2)]
    made = [agent.op(ADMIN, "UserCreateToken", **whose, name=name, scopes=["read:user"]) for name in names]
    assert [_login(token["sha1"]) for token in made] == [login] * 2
    listed = {token["name"]: token for token in agent.op(READ, "UserGetTokens", **whose)}
    assert [listed[name]["scopes"] for name in names] == [["read:user"]] * 2
    assert not any(token.get("sha1") for token in listed.values())

    # By the id and by the name.
    agent.op(ADMIN, "UserDeleteAccessToken", **whose, token=str(made[0]["id"]))
    agent.op(ADMIN, "UserDeleteAccessToken", **whose, token=names[1])

    assert [_login(token["sha1"]) for token in made] == ["", ""]
    assert not {*names} & {token["name"] for token in agent.op(READ, "UserGetTokens", **whose)}


def test_the_token_of_the_server_does_not_stand_in_for_a_wrong_password(agent: AgentSimulator) -> None:
    given = {"username": OTHER, "password": "wrong"}
    for group, operation, params in [
        (READ, "UserGetTokens", {}),
        (ADMIN, "UserCreateToken", {"name": NAME, "scopes": ["all"]}),
        (ADMIN, "UserDeleteAccessToken", {"token": "1"}),
    ]:
        with pytest.raises(ToolError, match="^API 401 "):
            agent.op(group, operation, **given, **params)
        with pytest.raises(ToolError, match="^API 401 "):
            agent.op(group, operation, **params, username="a\nb", password=PASSWORD)
    assert NAME not in [token["name"] for token in agent.op(READ, "UserGetTokens", username=OTHER)]


def test_a_token_that_may_only_read_gets_files(agent: AgentSimulator) -> None:
    token = agent.op(ADMIN, "UserCreateToken", name=NAME, scopes=["read:repository"])["sha1"]
    settings = Settings(gitea_url=TEST_GITEA["GITEA_URL"], gitea_token=token)
    with agent_session(GiteaClient(settings=settings)) as reader:
        found = reader.op(READ, "RepoGetFileContents", **REPO, files=["README.md", "absent"], ref="main")
        with pytest.raises(ToolError, match="^API 403 .*required scope"):
            reader.op(READ, "RepoGetFileContentsPost", **REPO, files=["README.md"])
    agent.op(ADMIN, "UserDeleteAccessToken", token=NAME)

    assert found == agent.op(READ, "RepoGetFileContentsPost", **REPO, files=["README.md", "absent"], ref="main")
    assert [item and item["path"] for item in found["items"]] == ["README.md", None]


def test_references_by_the_beginning_of_the_name(agent: AgentSimulator) -> None:
    for branch in ("release/1", "release/2"):
        agent.op(WRITE, "RepoCreateBranch", **REPO, new_branch_name=branch, old_ref_name="main")
    agent.op(WRITE, "RepoCreateTag", **REPO, tag_name="v1", target="main")

    def refs(**given: str) -> list[str]:
        return [ref["ref"] for ref in agent.op(READ, "RepoListGitRefs", **REPO, **given)]

    assert {"refs/heads/main", "refs/heads/release/1", "refs/tags/v1"} <= {*refs()}
    assert {*refs(ref="heads"), *refs(ref="tags")} == {*refs()}
    assert refs(ref="tags") == ["refs/tags/v1"]
    assert refs(ref="heads/release/") == ["refs/heads/release/1", "refs/heads/release/2"]
    assert refs(ref="heads/release/1") == ["refs/heads/release/1"]
    with pytest.raises(ToolError, match="^API 404 "):
        refs(ref="refs/heads/main")
