"""On a real Gitea: the operations that stand apart do what the ordinary ones of their endpoint refuse.

Every outcome is read back by other operations.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest
from conftest import ADMIN_USER, AgentSimulator
from mcp.server.mcpserver.exceptions import ToolError

pytestmark = pytest.mark.integration

READ, WRITE, EXECUTE = "gitea_read", "gitea_write", "gitea_execute"
DELETE, ADMIN = "gitea_delete", "gitea_admin_write"
REPO = {"owner": ADMIN_USER, "repo": f"kinds-{time.time_ns()}"}


@pytest.fixture(scope="module", autouse=True)
def world(agent: AgentSimulator) -> Iterator[None]:
    agent.op(WRITE, "CreateCurrentUserRepo", name=REPO["repo"], private=True, auto_init=True, default_branch="main")
    yield
    agent.op(DELETE, "RepoDelete", **REPO)


def _branch(agent: AgentSimulator, name: str, files: dict[str, str]) -> None:
    """A branch from main with one commit of its own."""
    agent.op(WRITE, "RepoCreateBranch", **REPO, new_branch_name=name, old_ref_name="main")
    created = [{"operation": "create", "path": path, "content": text} for path, text in files.items()]
    agent.op(WRITE, "RepoChangeFiles", **REPO, branch=name, files=created)


def _history(agent: AgentSimulator, branch: str) -> list[str]:
    return [commit["sha"] for commit in agent.op(READ, "RepoGetAllCommits", **REPO, sha=branch)["items"]]


def _blobs(agent: AgentSimulator, branch: str) -> dict[str, str]:
    return {entry["path"]: entry["sha"] for entry in agent.op(READ, "GetTree", **REPO, sha=branch)["tree"]}


def _texts(agent: AgentSimulator, branch: str) -> dict[str, str]:
    paths = _blobs(agent, branch).keys() - {"README.md"}
    return {path: agent.text(READ, "RepoGetRawFile", **REPO, filepath=path, ref=branch) for path in paths}


def test_an_edit_and_a_deletion_in_one_commit(agent: AgentSimulator) -> None:
    _branch(agent, "work", {"a": "1", "b": "2"})
    history, blobs = _history(agent, "work"), _blobs(agent, "work")
    edit = {"operation": "update", "path": "a", "content": "one", "sha": blobs["a"]}
    deletion = {"operation": "delete", "path": "b", "sha": blobs["b"]}
    commit = REPO | {"branch": "work"}

    with pytest.raises(ToolError, match="nothing was changed: b. RepoChangeAndDeleteFiles in gitea_delete"):
        agent.op(WRITE, "RepoChangeFiles", **commit, files=[edit, deletion])
    with pytest.raises(ToolError, match="^API 422 "):
        agent.op(DELETE, "RepoChangeAndDeleteFiles", **commit, files=[edit, deletion | {"sha": blobs["a"]}])
    assert (_history(agent, "work"), _texts(agent, "work")) == (history, {"a": "1", "b": "2"})

    agent.op(DELETE, "RepoChangeAndDeleteFiles", **commit, files=[edit, deletion])

    assert _texts(agent, "work") == {"a": "one"}
    after = _history(agent, "work")
    assert (len(after), after[1:]) == (len(history) + 1, history)


def test_a_force_push_over_an_existing_branch(agent: AgentSimulator) -> None:
    _branch(agent, "base", {"a": "1", "b": "2"})
    _branch(agent, "target", {"own": "lost"})
    base, target, blobs = _history(agent, "base"), _history(agent, "target"), _blobs(agent, "base")
    assert target[0] not in base
    edit = {"operation": "update", "path": "a", "content": "one", "sha": blobs["a"]}
    deletion = {"operation": "delete", "path": "b", "sha": blobs["b"]}
    patch = "--- a/a\n+++ b/a\n@@ -1 +1 @@\n-1\n\\ No newline at end of file\n+one\n\\ No newline at end of file\n"
    onto = REPO | {"branch": "base", "new_branch": "target"}

    for group, operation, params in [
        (WRITE, "RepoChangeFiles", {"files": [edit]}),
        (DELETE, "RepoChangeAndDeleteFiles", {"files": [edit, deletion]}),
        (WRITE, "RepoCreateFile", {"filepath": "c", "content": "3"}),
        (WRITE, "RepoUpdateFile", {"filepath": "a", "content": "one", "sha": blobs["a"]}),
        (DELETE, "RepoDeleteFile", {"filepath": "b", "sha": blobs["b"]}),
        (EXECUTE, "RepoApplyDiffPatch", {"content": patch}),
    ]:
        with pytest.raises(ToolError, match=r"^API 422 .*branch already exists \[name: target\]"):
            agent.op(group, operation, **onto, **params)
        with pytest.raises(ToolError, match="force_push - .*RepoForcePushFiles in gitea_execute"):
            agent.op(group, operation, **onto, **params, force_push=True)
    with pytest.raises(ToolError, match="new_branch and branch are both 'base'"):
        agent.op(EXECUTE, "RepoForcePushFiles", **onto | {"new_branch": "base"}, files=[edit])
    assert (_history(agent, "base"), _history(agent, "target")) == (base, target)

    agent.op(EXECUTE, "RepoForcePushFiles", **onto, files=[edit, deletion])

    after = _history(agent, "target")
    assert after[1:] == base
    assert target[0] not in after
    assert _texts(agent, "target") == {"a": "one"}
    assert _history(agent, "base") == base


def _merge(agent: AgentSimulator, group: str, operation: str, **params: Any) -> str | None:
    """The error of a merge, or None. Gitea checks a pull request anew when it gets to the last push."""
    deadline = time.monotonic() + 30
    while True:
        answer = agent.outcome(group, operation, **REPO, do="merge", **params)
        text = answer.content[0].text
        if "Please try again later" not in text or time.monotonic() > deadline:
            return text if answer.is_error else None
        time.sleep(0.2)


def test_a_merge_past_the_protection_of_a_branch(agent: AgentSimulator) -> None:
    agent.op(WRITE, "RepoCreateBranch", **REPO, new_branch_name="guarded", old_ref_name="main")
    agent.op(ADMIN, "RepoCreateBranchProtection", **REPO, rule_name="guarded", required_approvals=1)
    _branch(agent, "change", {"new": "x"})
    pull = agent.op(
        WRITE, "RepoCreatePullRequest", **REPO, title="t", head="change", base="guarded", body="<brief>b</brief>"
    )
    index = pull["number"]
    before = _history(agent, "guarded")

    refused = _merge(agent, EXECUTE, "RepoMergePullRequest", index=index)
    assert refused and "Does not have enough approvals" in refused
    refused = _merge(agent, EXECUTE, "RepoMergePullRequest", index=index, force_merge=True)
    assert refused and "force_merge - RepoForceMergePullRequest in gitea_admin_write" in refused
    assert agent.op(READ, "RepoGetPullRequest", **REPO, index=index)["merged"] is False
    assert _history(agent, "guarded") == before

    assert _merge(agent, ADMIN, "RepoForceMergePullRequest", index=index) is None

    assert agent.op(READ, "RepoGetPullRequest", **REPO, index=index)["merged"] is True
    assert _texts(agent, "guarded") == {"new": "x"}
    assert _history(agent, "change")[0] in _history(agent, "guarded")
