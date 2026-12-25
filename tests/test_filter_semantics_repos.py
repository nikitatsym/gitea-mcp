"""The query inputs of repositories, files and commits.

Gitea ignores unknown filters, so check both matching and non-matching rows.
"""

from __future__ import annotations

import pytest
from conftest import ADMIN_USER, file_text

pytestmark = pytest.mark.integration

PREFIX = "fsem-repos-"
TOPIC = f"{PREFIX}topic"

# Both repo names contain TOPIC, so a plain keyword search finds the pair while
# `topic=True` must keep only the one that actually carries the topic. The
# alpha/zulu tails give `sort`/`order` an unambiguous alphabetical pair.
REPO_TAGGED = f"{TOPIC}-alpha"
REPO_UNTAGGED = f"{TOPIC}-zulu"
REPO_PUBLIC = f"{PREFIX}public"

DEFAULT_BRANCH = "main"
REF_BRANCH = f"{PREFIX}ref"

REF_DIR = "refdir"
PROBE_PATH = f"{REF_DIR}/probe.txt"
BRANCH_ONLY_PATH = f"{REF_DIR}/branch-only.txt"
MARKER_PATH = "marker/outside.txt"

DEFAULT_TEXT = "probe content on the default branch\n"
BRANCH_TEXT = "probe content on the ref branch\n"
BRANCH_ONLY_TEXT = "file that exists only on the ref branch\n"
MARKER_TEXT = "commit target outside refdir\n"

PROBE_COMMIT = f"{PREFIX}add probe on default branch"
BRANCH_COMMIT = f"{PREFIX}rewrite probe on ref branch"
BRANCH_ONLY_COMMIT = f"{PREFIX}add branch-only file"
MARKER_COMMIT = f"{PREFIX}add marker outside refdir"


def _full(name: str) -> str:
    return f"{ADMIN_USER}/{name}"


def _searched_repos(agent, query: str, **params) -> list[str]:
    found = agent.op("gitea_read", "RepoSearch", q=query, **params)
    mine = f"{ADMIN_USER}/{PREFIX}"
    return [r["full_name"] for r in found if r["full_name"].startswith(mine)]


def _size(agent, **params) -> int:
    """Size of the probe file as RepoGetContents tells it."""
    return agent.op("gitea_read", "RepoGetContents",
        owner=ADMIN_USER, repo=REPO_TAGGED, filepath=PROBE_PATH, **params,
    )["size"]


def _raw_text(agent, **params) -> str:
    return file_text(agent, owner=ADMIN_USER, repo=REPO_TAGGED, filepath=PROBE_PATH, **params)


def _dir_entries(agent, **params) -> set[str]:
    entries = agent.op("gitea_read", "RepoGetDirContents",
        owner=ADMIN_USER, repo=REPO_TAGGED, filepath=REF_DIR, **params,
    )
    return {entry["name"] for entry in entries}


def _tree_paths(agent, **params) -> set[str]:
    branch = agent.op("gitea_read", "RepoGetBranch",
        owner=ADMIN_USER, repo=REPO_TAGGED, branch=DEFAULT_BRANCH,
    )
    tree = agent.op("gitea_read", "GetTree",
        owner=ADMIN_USER, repo=REPO_TAGGED, sha=branch["commit"]["id"], **params,
    )
    return {entry["path"] for entry in tree["tree"]}


def _commit_messages(agent, **params) -> list[str]:
    commits = agent.op("gitea_read", "RepoGetAllCommits",
        owner=ADMIN_USER, repo=REPO_TAGGED, limit=50, **params,
    )["items"]
    return [commit["message"] for commit in commits]


def _commit_stats(agent, **params) -> list:
    """From the full commits: the short ones have no stats unless they are asked for."""
    commits = agent.op("gitea_read", "RepoGetAllCommits",
        owner=ADMIN_USER, repo=REPO_TAGGED, limit=10, brief=False, **params,
    )["items"]
    return [commit.get("stats") for commit in commits]


def _create_file(agent, filepath: str, content: str, message: str, branch: str) -> None:
    agent.op("gitea_write", "RepoCreateFile",
        owner=ADMIN_USER, repo=REPO_TAGGED, filepath=filepath,
        content=content, message=message, branch=branch,
    )


def _delete_prefixed_repos(agent) -> None:
    """Before the tests too: an interrupted run leaves them."""
    for full_name in _searched_repos(agent, PREFIX):
        agent.op("gitea_delete", "RepoDelete", owner=ADMIN_USER, repo=full_name.split("/", 1)[1])


@pytest.fixture(scope="class")
def repos(agent):
    _delete_prefixed_repos(agent)
    for name, private in ((REPO_TAGGED, True), (REPO_UNTAGGED, True), (REPO_PUBLIC, False)):
        agent.op("gitea_write", "CreateCurrentUserRepo",
            name=name, private=private, auto_init=True, default_branch=DEFAULT_BRANCH,
        )
    # Deleting the repo (or its topics) leaves the global topic row behind with
    # repo_count=0 - Gitea exposes no API or cron to remove it. Accepted here:
    # the instance is disposable and `npm run gitea:down` wipes the volume.
    agent.op("gitea_write", "RepoUpdateTopics", owner=ADMIN_USER, repo=REPO_TAGGED, topics=[TOPIC])

    _create_file(agent, PROBE_PATH, DEFAULT_TEXT, PROBE_COMMIT, DEFAULT_BRANCH)
    probe = agent.op("gitea_read", "RepoGetContents",
        owner=ADMIN_USER, repo=REPO_TAGGED, filepath=PROBE_PATH,
    )
    # new_branch forks REF_BRANCH off the default branch and commits there,
    # leaving the default branch on DEFAULT_TEXT.
    agent.op("gitea_write", "RepoUpdateFile",
        owner=ADMIN_USER, repo=REPO_TAGGED, filepath=PROBE_PATH,
        content=BRANCH_TEXT, message=BRANCH_COMMIT, sha=probe["sha"],
        branch=DEFAULT_BRANCH, new_branch=REF_BRANCH,
    )
    _create_file(agent, BRANCH_ONLY_PATH, BRANCH_ONLY_TEXT, BRANCH_ONLY_COMMIT, REF_BRANCH)
    _create_file(agent, MARKER_PATH, MARKER_TEXT, MARKER_COMMIT, DEFAULT_BRANCH)
    yield
    _delete_prefixed_repos(agent)


@pytest.mark.usefixtures("repos")
class TestRepoFilterSemantics:
    def test_search_repos_query_narrows_the_result(self, agent):
        broad = _searched_repos(agent, TOPIC)
        assert _full(REPO_TAGGED) in broad
        assert _full(REPO_UNTAGGED) in broad

        narrow = _searched_repos(agent, REPO_TAGGED)
        assert _full(REPO_TAGGED) in narrow
        assert _full(REPO_UNTAGGED) not in narrow

    def test_search_repos_topic_matches_topics_only(self, agent):
        unfiltered = _searched_repos(agent, TOPIC)
        assert _full(REPO_TAGGED) in unfiltered
        assert _full(REPO_UNTAGGED) in unfiltered

        filtered = _searched_repos(agent, TOPIC, topic=True)
        assert _full(REPO_TAGGED) in filtered
        assert _full(REPO_UNTAGGED) not in filtered

    def test_search_repos_sort_order_reorders_results(self, agent):
        ascending = _searched_repos(agent, TOPIC, sort="alpha", order="asc")
        descending = _searched_repos(agent, TOPIC, sort="alpha", order="desc")

        assert ascending.index(_full(REPO_TAGGED)) < ascending.index(_full(REPO_UNTAGGED))
        assert descending.index(_full(REPO_TAGGED)) > descending.index(_full(REPO_UNTAGGED))

    def test_admin_list_repos_private_widens_to_private_repos(self, agent):
        """`private` tells whether to include the private ones, not which ones to select."""
        listed = {repo["full_name"]: repo for repo in agent.op("gitea_admin_read", "AdminListRepos")}

        assert listed[_full(REPO_TAGGED)]["private"] is True
        assert listed[_full(REPO_UNTAGGED)]["private"] is True
        assert listed[_full(REPO_PUBLIC)]["private"] is False

        public_only = {
            repo["full_name"]
            for repo in agent.op("gitea_admin_read", "AdminListRepos", private=False)
        }
        assert _full(REPO_TAGGED) not in public_only
        assert _full(REPO_UNTAGGED) not in public_only
        assert _full(REPO_PUBLIC) in public_only

    def test_contents_ref_selects_the_branch(self, agent):
        assert len(DEFAULT_TEXT) != len(BRANCH_TEXT)
        assert _size(agent) == len(DEFAULT_TEXT)
        assert _size(agent, ref=REF_BRANCH) == len(BRANCH_TEXT)

    def test_raw_file_ref_selects_the_branch(self, agent):
        assert _raw_text(agent) == DEFAULT_TEXT
        assert _raw_text(agent, ref=REF_BRANCH) == BRANCH_TEXT

    def test_dir_contents_ref_selects_the_branch(self, agent):
        default_entries = _dir_entries(agent)
        branch_entries = _dir_entries(agent, ref=REF_BRANCH)
        probe_name = PROBE_PATH.split("/")[-1]
        branch_only_name = BRANCH_ONLY_PATH.split("/")[-1]

        assert probe_name in default_entries
        assert branch_only_name not in default_entries
        assert {probe_name, branch_only_name} <= branch_entries

    def test_get_git_tree_recursive_lists_nested_paths(self, agent):
        shallow = _tree_paths(agent)
        deep = _tree_paths(agent, recursive=True)

        assert REF_DIR in shallow
        assert PROBE_PATH not in shallow
        assert {REF_DIR, PROBE_PATH} <= deep

    def test_list_commits_sha_selects_the_branch_history(self, agent):
        """`sha` walks the named branch: the branch-only commit is reachable only
        with it, and the shared default-branch commit stays in both walks."""
        default_history = _commit_messages(agent)
        branch_history = _commit_messages(agent, sha=REF_BRANCH)

        assert PROBE_COMMIT in default_history
        assert BRANCH_ONLY_COMMIT not in default_history
        assert {PROBE_COMMIT, BRANCH_ONLY_COMMIT} <= set(branch_history)

    def test_list_commits_path_excludes_untouched_commits(self, agent):
        """`path` keeps only commits that touched it: the commit on another path
        drops out, though both are in the unfiltered history."""
        unfiltered = _commit_messages(agent)
        assert PROBE_COMMIT in unfiltered
        assert MARKER_COMMIT in unfiltered

        filtered = _commit_messages(agent, path=PROBE_PATH)
        assert PROBE_COMMIT in filtered
        assert MARKER_COMMIT not in filtered

    def test_list_commits_stat_toggles_diff_stats(self, agent):
        """`stat` decides whether per-commit diff stats are computed at all -
        the same commits come back with and without a `stats` object."""
        with_stats = _commit_stats(agent, stat=True)
        without_stats = _commit_stats(agent, stat=False)

        assert with_stats
        assert len(with_stats) == len(without_stats)
        assert all({"total", "additions", "deletions"} <= set(s) for s in with_stats)
        assert all(s is None for s in without_stats)
