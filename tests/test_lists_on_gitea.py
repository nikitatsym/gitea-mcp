"""Lists of a real Gitea, read page by page along `next`, against what is known to be there.

There is a list for every way in which Gitea tells the end, see `End` in client.py. What the API
cannot make, or makes one call at a time, is put into the database and the git repositories.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Iterator
from contextlib import ExitStack
from typing import Any

import httpx2
import pytest
from conftest import ADMIN_USER, TEST_GITEA, TESTS_DIR, AgentSimulator, agent_session

from gitea_mcp import GiteaClient, Settings

pytestmark = pytest.mark.integration

REPO = "lists-repo"
USER = "lists-user"
PASSWORD = "Lists12345"
TARGET = {"owner": ADMIN_USER, "repo": REPO}
MANY = 45  # more than the 30 rows that Gitea serves if it is not asked for a number


def _in_container(*command: str, stdin: str) -> str:
    compose = ["docker", "compose", "-f", str(TESTS_DIR / "docker-compose.yml"), "exec", "-T", "-u", "git"]
    command = (*compose, "gitea", *command)
    return subprocess.run(command, input=stdin, check=True, stdout=subprocess.PIPE, text=True).stdout


def _sql(statements: str) -> list[str]:
    script = f".timeout 10000\n.bail on\n{statements}"
    return _in_container("sqlite3", "/data/gitea/gitea.db", stdin=script).splitlines()


def _numbers(count: int) -> str:
    return f"WITH RECURSIVE s(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM s WHERE n < {count})"


def _copy_row(table: str, where: str, count: int, **changes: str) -> None:
    """Insert `count` copies of a row; the changes are SQL, where `n` counts the copies."""
    changed = ", ".join(f"`{name}` = {value}" for name, value in changes.items())
    _sql(
        f"CREATE TEMP TABLE copy AS {_numbers(count)} SELECT * FROM `{table}`, s WHERE {where};"
        f"UPDATE copy SET id = NULL, {changed};"
        "ALTER TABLE copy DROP COLUMN n;"
        f"INSERT INTO `{table}` SELECT * FROM copy;"
    )


def _commit(git_dir: str, branch: str, commits: list[dict[str, str]], *, onto: bool = False) -> None:
    """Add commits, each given as its files, to a branch that exists already if `onto`."""
    stream = ""
    for i, files in enumerate(commits):
        stream += f"commit refs/heads/{branch}\ncommitter T <t@test.local> {1_700_000_000 + i} +0000\n"
        stream += "data 1\nc\n"
        stream += f"from refs/heads/{branch}^0\n" if onto and i == 0 else ""
        for path, content in files.items():
            stream += f"M 644 inline {path}\ndata {len(content)}\n{content}\n"
        stream += "\n"
    path = f"/data/git/repositories/{ADMIN_USER}/{git_dir}"
    _in_container("git", "-C", path, "fast-import", "--quiet", stdin=stream)


def _pages(agent: AgentSimulator, operation: str, *, group: str = "gitea_read", **params: Any) -> list[Any]:
    """The answers from the asked one on, each asked for with nothing but `next`."""
    answers = []
    following: Any = params
    while following:
        answers.append(agent.op(group, operation, **following))
        following = answers[-1].get("next")
        assert len(answers) < 40, "the pages do not end"
    return answers


def _walk(agent: AgentSimulator, operation: str, *, key: str, field: str = "items", **params: Any) -> list[Any]:
    return [row[key] for page in _pages(agent, operation, **params) for row in page[field]]


@pytest.fixture(scope="module")
def repo(agent: AgentSimulator) -> Iterator[int]:
    """A repository of the admin; its id."""
    with ExitStack() as cleanup:
        created = agent.op(
            "gitea_write", "CreateCurrentUserRepo", name=REPO, auto_init=True, default_branch="main", private=False
        )
        cleanup.callback(agent.op, "gitea_delete", "RepoDelete", **TARGET)
        agent.op(
            "gitea_admin_write", "AdminCreateUser",
            username=USER, email=f"{USER}@test.local", password=PASSWORD, must_change_password=False,
        )
        cleanup.callback(agent.op, "gitea_admin_write", "AdminDeleteUser", username=USER, purge=True)
        yield created["id"]


@pytest.fixture(scope="module")
def commits(repo: int) -> list[str]:
    """The 120 commits of log.txt on the branch `history`, the newest first."""
    _commit(f"{REPO}.git", "history", [{"log.txt": str(i)} for i in range(120)])
    path = f"/data/git/repositories/{ADMIN_USER}/{REPO}.git"
    return _in_container("git", "-C", path, "rev-list", "history", stdin="").splitlines()


def test_a_list_of_labels(agent: AgentSimulator, repo: int) -> None:
    names = [f"l{i}" for i in range(6)]
    for name in names:
        agent.op("gitea_write", "IssueCreateLabel", **TARGET, name=name, color="#00ff00")

    pages = _pages(agent, "IssueListLabels", **TARGET, page=1, limit=2)

    assert [[label["name"] for label in page["items"]] for page in pages] == [names[:2], names[2:4], names[4:]]
    assert [label["name"] for label in agent.op("gitea_read", "IssueListLabels", **TARGET)] == names


def test_a_list_that_the_repository_does_not_have_is_empty(agent: AgentSimulator, repo: int) -> None:
    for operation in ("IssueGetMilestonesList", "RepoListStatusesByRef", "RepoListHooks", "RepoListReleases"):
        where = TARGET | ({"ref": "main"} if "Ref" in operation else {})
        assert agent.op("gitea_read", operation, **where) == []
        assert agent.op("gitea_read", operation, **where, page=1) == {"items": []}
    assert agent.op("gitea_read", "RepoGetIssueTemplates", **TARGET) == []
    assert agent.op("gitea_read", "ListWorkflowJobs", **TARGET) == {"items": []}
    index = agent.op("gitea_write", "CreateIssue", **TARGET, title="t", body="<brief>t</brief>")["number"]
    comment = agent.op("gitea_write", "IssueCreateComment", **TARGET, index=index, body="c")["id"]
    assert agent.op("gitea_read", "IssueGetIssueReactions", **TARGET, index=index) == []
    assert agent.op("gitea_read", "IssueGetIssueReactions", **TARGET, index=index, page=1) == {"items": []}
    assert agent.op("gitea_read", "IssueGetCommentReactions", **TARGET, id=comment) == []


def test_a_list_of_wiki_pages_and_the_revisions_of_one(agent: AgentSimulator, repo: int) -> None:
    """The folder in the wiki takes a place on a page, but Gitea does not show it."""
    agent.op("gitea_write", "RepoCreateWikiPage", **TARGET, title="Home", content="x")
    files = {f"{name}.md": "x" for name in ("A", "B", "Y", "Z")} | {f"Folder/{i}.md": "x" for i in range(3)}
    _commit(f"{REPO}.wiki.git", "main", [files, *({"Home.md": str(i)} for i in range(119))], onto=True)

    titles = [
        [page["title"] for page in answer["items"]]
        for answer in _pages(agent, "RepoGetWikiPages", **TARGET, page=1, limit=2)
    ]
    revisions = _pages(agent, "RepoGetWikiPageRevisions", **TARGET, pageName="Home")

    assert titles == [["A", "B"], ["Home"], ["Y", "Z"]]
    assert [len(answer["commits"]) for answer in revisions] == [50, 50, 20, 0]
    assert len({commit["sha"] for answer in revisions for commit in answer["commits"]}) == 120
    assert {answer["count"] for answer in revisions} == {120}


def test_the_commits_of_a_path(agent: AgentSimulator, commits: list[str]) -> None:
    history = TARGET | {"sha": "history", "brief": False}

    pages = _pages(agent, "RepoGetAllCommits", **history, path="log.txt", limit=10)
    walked = _walk(agent, "RepoGetAllCommits", **history, limit=40, key="sha")

    assert [len(page["items"]) for page in pages] == [50, 50, 20]
    assert [commit["sha"] for page in pages for commit in page["items"]] == commits
    assert walked == commits


@pytest.mark.parametrize(
    "states",
    [
        ["success"],
        ["success", "skipped"],
        ["success", "warning"],
        ["success", "pending"],
        ["pending", "failure"],
        ["success", "error"],
    ],
)
def test_the_combined_status_is_that_of_gitea(
    agent: AgentSimulator, commits: list[str], states: list[str]
) -> None:
    where = TARGET | {"sha": commits[-1 - "psewf".index(states[-1][0]) - len(states) * 5]}
    for i, state in enumerate(states):
        agent.op("gitea_write", "RepoCreateStatus", **where, context=f"c{i}", state=state)
    url = f"{TEST_GITEA['GITEA_URL']}/api/v1/repos/{ADMIN_USER}/{REPO}/commits/{where['sha']}/status"
    own = httpx2.get(url, headers={"Authorization": f"token {TEST_GITEA['GITEA_TOKEN']}"}).json()

    combined = agent.op("gitea_read", "RepoGetCombinedStatusByRef", **TARGET, ref=where["sha"])

    assert combined == own
    assert combined["total_count"] == len(states)


def test_the_combined_status_covers_more_than_a_page(agent: AgentSimulator, commits: list[str]) -> None:
    """Of the 61 contexts the oldest one failed, so Gitea's first page says success."""
    where = TARGET | {"sha": commits[0]}
    for i in range(61):
        state = "success" if i else "failure"
        agent.op("gitea_write", "RepoCreateStatus", **where, context=f"c{i}", state=state)

    combined = agent.op("gitea_read", "RepoGetCombinedStatusByRef", **TARGET, ref=commits[0])

    assert (combined["state"], combined["total_count"]) == ("failure", 61)
    assert {status["context"] for status in combined["statuses"]} == {f"c{i}" for i in range(61)}


def test_the_files_of_a_commit(agent: AgentSimulator, repo: int) -> None:
    paths = [f"many/{i:02}.txt" for i in range(MANY)]
    files = [{"operation": "create", "path": path, "content": path} for path in paths]
    changed = agent.op("gitea_write", "RepoChangeFiles", **TARGET, files=files, branch="main")
    # What the description says: the answer is short, the commit is not.
    assert len(changed["files"]) == 30

    tree = _pages(agent, "GetTree", **TARGET, sha="main:many", per_page=20)
    assert [len(page["tree"]) for page in tree] == [20, 20, 5]
    assert [f"many/{entry['path']}" for page in tree for entry in page["tree"]] == paths
    assert {page["total_count"] for page in tree} == {MANY}
    asked = [*paths[:3], "absent", *paths[3:]]
    for operation in ("RepoGetFileContentsPost", "GetFilesContentsQuery"):
        pages = _pages(agent, operation, **TARGET, files=asked)
        assert [len(page["items"]) for page in pages] == [30, MANY + 1 - 30]
        found = [entry and entry["path"] for page in pages for entry in page["items"]]
        assert found == [None if path == "absent" else path for path in asked]


def test_a_timeline(agent: AgentSimulator, repo: int) -> None:
    index = agent.op("gitea_write", "CreateIssue", **TARGET, title="t", body="<brief>t</brief>")["number"]
    issue = TARGET | {"index": index}
    comments = [agent.op("gitea_write", "IssueCreateComment", **issue, body=str(i))["id"] for i in range(5)]

    found: list[int] = []
    following: Any = issue | {"page": 1, "limit": 2}
    for size in (2, 2, 1, 0, 0):
        answer = agent.op("gitea_read", "IssueGetCommentsAndTimeline", **following)
        assert len(answer["items"]) == size
        found += [event["id"] for event in answer["items"]]
        following = answer["next"]

    assert found == comments
    whole = agent.op("gitea_read", "IssueGetCommentsAndTimeline", **issue)
    assert [event["id"] for event in whole] == comments


def test_reviews_that_the_reader_may_not_see(agent: AgentSimulator, repo: int) -> None:
    """Gitea cuts the page first and then drops the pending review, so the second page is empty."""
    agent.op("gitea_write", "RepoCreateFile", **TARGET, filepath="r.txt", content="x", new_branch="review")
    pull = agent.op(
        "gitea_write", "RepoCreatePullRequest", **TARGET, title="t", head="review", base="main", body="<brief>t</brief>"
    )
    where = TARGET | {"index": pull["number"]}
    token = httpx2.post(
        f"{TEST_GITEA['GITEA_URL']}/api/v1/users/{USER}/tokens",
        json={"name": "reader", "scopes": ["all"]}, auth=(USER, PASSWORD),
    )
    settings = Settings(
        gitea_url=TEST_GITEA["GITEA_URL"], gitea_token=token.raise_for_status().json()["sha1"]
    )

    with agent_session(GiteaClient(settings=settings)) as reader:
        reviews = [
            writer.op("gitea_write", "RepoCreatePullReview", **where, event=event, body=event)["id"]
            for writer, event in ((agent, "COMMENT"), (agent, "PENDING"), (reader, "COMMENT"))
        ]
        pages = _pages(reader, "RepoListPullReviews", **where, page=1, limit=1)
        whole = reader.op("gitea_read", "RepoListPullReviews", **where)

    assert [[review["id"] for review in page["items"]] for page in pages] == [reviews[:1], [], reviews[2:]]
    assert [review["id"] for review in whole] == [reviews[0], reviews[2]]


@pytest.mark.parametrize("counter", [1, 9])
def test_stars_with_a_counter_that_is_off(agent: AgentSimulator, repo: int, counter: int) -> None:
    names = [f"{USER}{n}" for n in range(1, 6)]
    _copy_row("user", f"name = '{USER}'", 5, name="name || n", lower_name="name || n", email="n || email")
    try:
        _sql(
            f"INSERT INTO star (uid, repo_id) SELECT id, {repo} FROM user WHERE name GLOB '{USER}[0-9]';"
            f"UPDATE repository SET num_stars = {counter} WHERE id = {repo};"
        )
        walked = _walk(agent, "RepoListStargazers", **TARGET, page=1, limit=2, key="login")
        whole = agent.op("gitea_read", "RepoListStargazers", **TARGET)
    finally:
        _sql(
            f"DELETE FROM star WHERE repo_id = {repo};"
            f"UPDATE repository SET num_stars = 0 WHERE id = {repo};"
            f"DELETE FROM user WHERE name GLOB '{USER}[0-9]';"
        )

    assert walked == names
    assert [user["login"] for user in whole] == names


def test_runs_that_gitea_leaves_out_of_the_page_and_of_the_number(agent: AgentSimulator, repo: int) -> None:
    """The run of a deleted repository; Gitea takes it off the number on the page where it was."""
    workflow = "on: push\njobs:\n  check:\n    runs-on: nobody\n    steps:\n      - run: echo\n"
    agent.op("gitea_write", "RepoCreateFile", **TARGET, filepath=".gitea/workflows/p.yml", content=workflow)
    deadline = time.monotonic() + 20
    while not (runs := agent.op("gitea_read", "GetWorkflowRuns", **TARGET)["items"]):
        assert time.monotonic() < deadline, "the push started no run"
        time.sleep(0.2)
    where = f"id = {runs[0]['id']}"
    _copy_row("action_run", where, 4, index="`index` + n")
    _copy_row("action_run", where, 1, index="0", repo_id="987654321")
    _copy_row("action_run", where, 1, index="`index` + 9")
    ids = _sql("SELECT id FROM action_run WHERE repo_id IN (SELECT id FROM repository) ORDER BY id DESC;")
    try:
        # The hidden run is the second one, so the first page seems to hold all the others.
        found = _walk(
            agent, "ListAdminWorkflowRuns", group="gitea_admin_read", limit=len(ids), key="id"
        )
        own = _walk(agent, "GetWorkflowRuns", **TARGET, limit=2, key="id")
    finally:
        _sql("DELETE FROM action_run WHERE repo_id = 987654321;")

    assert [str(id_) for id_ in found] == ids
    assert len(own) == 6
    assert {str(id_) for id_ in own} <= set(ids)


def test_artifacts_beyond_the_first_30(agent: AgentSimulator, repo: int) -> None:
    run = agent.op("gitea_read", "GetWorkflowRuns", **TARGET)["items"][0]["id"]
    _sql(
        "INSERT INTO action_artifact (run_id, repo_id, content_encoding, artifact_path, artifact_name, status)"
        f" {_numbers(MANY)} SELECT {run}, {repo}, 'application/zip', 'a' || n, 'a' || n, 2 FROM s;"
    )
    names = [f"a{n}" for n in range(1, MANY + 1)]

    pages = _pages(agent, "GetArtifacts", **TARGET)
    of_run = agent.op("gitea_read", "GetArtifactsOfRun", **TARGET, run=run)
    walked = _walk(agent, "GetArtifactsOfRun", **TARGET, run=run, page=1, limit=20, key="name")

    assert [[artifact["name"] for artifact in page["items"]] for page in pages] == [
        names[:20], names[20:40], names[40:],
    ]
    assert [artifact["name"] for artifact in of_run] == names
    assert walked == names


@pytest.mark.parametrize(
    ("group", "operation", "where"),
    [
        ("gitea_read", "GetRepoRunners", TARGET),
        ("gitea_read", "GetOrgRunners", {"org": "lists-org"}),
        ("gitea_read", "GetUserRunners", {}),
        ("gitea_admin_read", "GetAdminRunners", {}),
    ],
)
def test_runners_beyond_the_first_30(
    agent: AgentSimulator, repo: int, group: str, operation: str, where: dict[str, str]
) -> None:
    owner = {"GetOrgRunners": "lists-org", "GetUserRunners": ADMIN_USER}.get(operation)
    if operation == "GetOrgRunners":
        agent.op("gitea_write", "OrgCreate", username="lists-org", visibility="private")
    owner_id = _sql(f"SELECT id FROM user WHERE name = '{owner}';")[0] if owner else 0
    repo_id = repo if operation == "GetRepoRunners" else 0
    _sql(
        "INSERT INTO action_runner (uuid, token_hash, name, owner_id, repo_id, agent_labels)"
        f" {_numbers(MANY)} SELECT 'lists' || n, 'lists' || n, 'r' || n, {owner_id}, {repo_id}, '[]' FROM s;"
    )
    try:
        whole = agent.op(group, operation, **where)
        walked = _walk(agent, operation, group=group, **where, page=1, limit=20, key="name")
    finally:
        _sql("DELETE FROM action_runner WHERE uuid LIKE 'lists%';")
        if operation == "GetOrgRunners":
            agent.op("gitea_delete", "OrgDelete", org="lists-org")

    names = {f"r{n}" for n in range(1, MANY + 1)}
    assert {runner["name"] for runner in whole} == names
    assert len(whole) == len(walked) == MANY
    assert set(walked) == names


def test_tokens_beyond_the_first_30(agent: AgentSimulator, repo: int) -> None:
    _sql(
        "INSERT INTO access_token (uid, name, token_hash, scope)"
        f" {_numbers(MANY)} SELECT (SELECT id FROM user WHERE name = '{USER}'), 't' || n, 'lists' || n, 'all' FROM s;"
    )

    tokens = agent.op("gitea_read", "ListUserAccessTokens", username=USER, password=PASSWORD)

    assert {f"t{n}" for n in range(1, MANY + 1)} <= {token["name"] for token in tokens}
