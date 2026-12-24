"""Lists: what comes back, whether it is all of it and how to get the rest, on a server that is not Gitea.

Gitea tells where a list ends in several ways, see `End` in client.py. The operations and the
forms of their answers are read from the spec, without the generated files.
"""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx2
import pytest
from conftest import agent_session, mock_client
from spec import TABLE, keeps_fields, list_answer, open_inputs, page_defaults

REPO = {"owner": "me", "repo": "proj"}
LISTS = [operation for operation in TABLE if page_defaults(operation)]
PAGED = [operation for operation in LISTS if not TABLE[operation].get("whole")]
# What a stand-in of the endpoint has to tell; the others give the number of the rows.
SIGNALS = {"link": "link", "unknown": "page", "truncated": "truncated"}


class Gitea:
    """Serves the numbered rows of one list and drops the hidden ones after it has cut the page.

    `total` is what it tells about the end: "rows" their number, "body" the same but only in the
    body, if that is an object, "runs" the number without the rows that this page hides, "page" the
    rows of the page, "link" and "truncated" whether there is a next page, a number a counter that
    is off.
    """

    def __init__(
        self, operation: str, count: int, *, cap: int = 50, hidden: Any = (), total: Any = None
    ) -> None:
        self.operation = operation
        self.rows = [{"id": i, "status": "success"} for i in range(count)]
        self.cap = cap
        self.hidden = hidden
        self.total = total or SIGNALS.get(TABLE[operation].get("end"), "rows")
        self.queries: list[dict[str, str]] = []
        kinds = {"integer": 1, "string": "x"}
        self.where = {
            field.name: kinds[field.schema["type"]]
            for field in open_inputs(operation)
            if field.required or field.filled
        }
        if "brief" in TABLE[operation].get("extra", {}):
            self.where["brief"] = False

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/v1/settings/api":
            return httpx2.Response(200, json={"max_response_items": self.cap, "default_paging_num": 30})
        query = dict(request.url.params)
        self.queries.append(query)
        size = int(query.get("limit", query.get("per_page", self.cap)))
        size = min(size, self.cap) if size > 0 else 30
        start = (max(int(query.get("page", 1)), 1) - 1) * size
        cut = self.rows[start : start + size]
        found = [row for row in cut if row["id"] not in self.hidden]
        more = start + size < len(self.rows)
        totals = {"rows": len(self.rows), "body": len(self.rows), "page": len(found)}
        totals["runs"] = len(self.rows) - (len(cut) - len(found))
        total = totals.get(self.total, self.total)
        headers = {}
        if self.total == "link":
            headers = {"Link": '<x>; rel="next"'} if more else {}
        elif self.total not in ("body", "truncated"):
            headers = {"X-Total-Count": str(total)}
        # Gitea answers null for some empty lists.
        answer = list_answer(
            self.operation, found or None, total_count=total, truncated=more, sha="s", state="success"
        )
        return httpx2.Response(200, content=json.dumps(answer), headers=headers)

    def call(self, **params: Any) -> Any:
        with agent_session(mock_client(self)) as agent:
            return agent.op(TABLE[self.operation]["group"], self.operation, **params)

    def ids(self, answer: Any) -> list[int]:
        if keeps_fields(self.operation):
            (rows,) = (value for value in answer.values() if isinstance(value, list))
        else:
            rows = answer["items"] if isinstance(answer, dict) else answer
        return [row["id"] for row in rows]

    def walk(self, **params: Any) -> list[list[int]]:
        """The pages from the asked one on, each asked for with nothing but `next`."""
        pages = []
        following: Any = self.where | params
        while following:
            answer = self.call(**following)
            pages.append(self.ids(answer))
            following = answer.get("next")
            assert len(pages) < 20, "the pages do not end"
        return pages


@pytest.mark.parametrize("operation", [o for o in PAGED if TABLE[o].get("end") != "unknown"])
def test_next_leads_through_the_whole_list(operation: str) -> None:
    sizes = page_defaults(operation).keys() - {"page"}
    gitea = Gitea(operation, 120)

    pages = gitea.walk(page=1, **dict.fromkeys(sizes, 50))

    # The size of a page of revisions is not told, so an empty page has to show the end.
    after = [[]] if operation == "RepoGetWikiPageRevisions" else []
    assert pages == [[*range(50)], [*range(50, 100)], [*range(100, 120)], *after]


@pytest.mark.parametrize(
    ("operation", "params"), [(o, {}) for o in LISTS] + [(o, {"page": 1}) for o in PAGED]
)
def test_the_form_of_an_answer_does_not_depend_on_the_data(operation: str, params: Any) -> None:
    forms = []
    for count in (0, 1):
        gitea = Gitea(operation, count)
        answer = gitea.call(**gitea.where, **params)
        assert gitea.ids(answer) == [*range(count)]
        forms.append(sorted(answer.keys() - {"next"}) if isinstance(answer, dict) else list)

    assert forms[0] == forms[1]
    is_plain = not params and "page_size" not in TABLE[operation] and not keeps_fields(operation)
    assert (forms[0] is list) == is_plain
    assert is_plain or keeps_fields(operation) or forms[0] == ["items"]


@pytest.mark.parametrize("limit", [1, 100])
@pytest.mark.parametrize(
    ("operation", "total", "requests"),
    # Without any number, an empty page has to show the end.
    [("AdminSearchUsers", "rows", 3), ("AdminSearchUsers", "body", 4), ("GetRepoRunners", "body", 3)],
)
def test_a_list_without_a_page_is_whole_whatever_the_page_size(operation, total, requests, limit) -> None:
    gitea = Gitea(operation, 7, cap=3, total=total)

    assert gitea.ids(gitea.call(**gitea.where, limit=limit)) == [*range(7)]
    assert [q["page"] for q in gitea.queries] == ["1", "2", "3", "4"][:requests]


@pytest.mark.parametrize(
    "operation",
    [
        *("GetAdminRunners", "GetOrgRunners", "GetRepoRunners", "GetUserRunners"),
        *("GetArtifacts", "GetArtifactsOfRun"),
    ],
)
def test_the_pages_that_the_spec_does_not_declare_are_there(operation: str) -> None:
    gitea = Gitea(operation, 120, total="body")

    assert [i for page in gitea.walk(page=1) for i in page] == [*range(120)]


@pytest.mark.parametrize(
    ("operation", "count", "hidden", "total", "pages"),
    [
        # The second page is empty, and it is not the end.
        ("OrgListTeamRepos", 200, range(40, 110), None, [range(40), [], range(110, 150), range(150, 200)]),
        ("RepoGetWikiPages", 200, range(40, 110), None, [range(40), [], range(110, 150), range(150, 200)]),
        # Gitea takes the hidden run off the number, so the first page seems to be all.
        ("GetWorkflowRuns", 51, [3], "runs", [[*range(3), *range(4, 50)], [50]]),
        # A counter that is too low, and one that is too high.
        ("RepoListStargazers", 70, (), "3", [range(50), range(50, 70)]),
        ("RepoListStargazers", 70, (), "90", [range(50), range(50, 70), []]),
        # The last page is full.
        ("AdminSearchUsers", 100, (), None, [range(50), range(50, 100)]),
        ("RepoGetWikiPageRevisions", 100, (), None, [range(50), range(50, 100), []]),
        ("GetTree", 0, (), None, [[]]),
    ],
)
def test_the_end_is_told_only_when_it_is_certain(operation, count, hidden, total, pages) -> None:
    gitea = Gitea(operation, count, hidden=hidden, total=total)
    sizes = page_defaults(operation).keys() - {"page"}

    assert gitea.walk(page=1, **dict.fromkeys(sizes, 50)) == [[*page] for page in pages]
    if operation in ("OrgListTeamRepos", "RepoGetWikiPages", "RepoListStargazers"):
        assert gitea.ids(gitea.call(**gitea.where)) == [i for page in pages for i in page]


@pytest.mark.parametrize(
    ("asked", "first"),
    [({"page": 0, "limit": 50}, 50), ({"page": 1, "limit": 100}, 50), ({"page": 1, "limit": 0}, 30)],
)
def test_a_page_and_a_size_that_gitea_changes_do_not_mislead(asked: Any, first: int) -> None:
    gitea = Gitea("AdminSearchUsers", 120)

    pages = gitea.walk(**asked)

    assert len(pages[0]) == first
    assert [i for page in pages for i in page] == [*range(120)]
    assert pages[-1]


def test_next_repeats_the_request_with_its_filters() -> None:
    gitea = Gitea("IssueListIssues", 50)
    since = "2026-01-02T03:04:05+03:00"

    first = gitea.call(**REPO, q="a,b", since=since, limit=30, brief=False)
    gitea.call(**first["next"])

    assert first["next"] == REPO | {
        "q": "a,b", "since": since, "limit": 30, "brief": False, "page": 2
    }
    assert gitea.queries[1] == gitea.queries[0] | {"page": "2"}


def test_the_end_of_a_timeline_is_never_told() -> None:
    gitea = Gitea("IssueGetCommentsAndTimeline", 200, hidden=range(40, 110))
    issue = REPO | {"index": 1}

    assert gitea.ids(gitea.call(**issue)) == [*range(40), *range(110, 200)]
    assert len(gitea.queries) == 7
    assert gitea.call(**issue, page=2) == {"items": [], "next": issue | {"page": 3, "limit": 50}}
    assert gitea.call(**issue, page=9) == {"items": [], "next": issue | {"page": 10, "limit": 50}}


@pytest.mark.parametrize(
    ("states", "state"),
    [
        (["success"] * 50 + ["failure"], "failure"),
        (["warning"] + ["success"] * 50, "failure"),
        (["success"] * 50 + ["pending"], "pending"),
        (["success"] * 50 + ["skipped"], "success"),
        ([], "pending"),
    ],
)
def test_the_state_of_a_commit_is_that_of_all_its_statuses(states: list[str], state: str) -> None:
    gitea = Gitea("RepoGetCombinedStatusByRef", len(states))
    for row, status in zip(gitea.rows, states, strict=True):
        row["status"] = status

    answer = gitea.call(**gitea.where)

    assert (answer["state"], answer["total_count"]) == (state, len(states))
    assert [row["status"] for row in answer["statuses"]] == states
    assert answer["sha"] == "s"
    assert "next" not in answer


def test_a_page_of_the_commits_of_a_path_has_50_of_them() -> None:
    gitea = Gitea("RepoGetAllCommits", 120)

    assert [len(page) for page in gitea.walk(path="a.txt", limit=10)] == [50, 50, 20]
    assert [len(page) for page in gitea.walk(path="", limit=60)] == [50, 50, 20]


@pytest.mark.parametrize("operation", ["IssueGetCommentReactions", "RepoGetIssueTemplates"])
def test_an_empty_list_is_a_list(operation: str) -> None:
    where = REPO | ({"id": 1} if operation == "IssueGetCommentReactions" else {})
    with agent_session(mock_client(lambda r: httpx2.Response(200, content="null"))) as agent:
        assert agent.op("gitea_read", operation, **where) == []


@pytest.mark.parametrize("operation", ["RepoGetFileContentsPost", "RepoGetFileContents"])
def test_next_has_the_files_that_gitea_left_out(operation: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.params["ref"] == "dev"
        names = json.loads(request.content or request.url.params["body"])["files"]
        return httpx2.Response(200, json=[None if n == "f3" else {"path": n} for n in names[:30]])

    names = [f"f{i}" for i in range(70)]
    found: list[Any] = []
    following: Any = REPO | {"files": names, "ref": "dev"}
    with agent_session(mock_client(handler)) as agent:
        for rest in (40, 10, 0):
            answer = agent.op("gitea_read", operation, **following)
            found += answer["items"]
            following = answer.get("next")
            assert len(following["files"] if following else []) == rest
        assert agent.op("gitea_read", operation, **REPO, files=[], ref="dev") == {"items": []}

    assert found == [None if n == "f3" else {"path": n} for n in names]


def test_the_list_of_tokens_is_whole() -> None:
    gitea = Gitea("AdminSearchUsers", 70)
    credentials = set()

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/v1/users/me/tokens":
            credentials.add(request.headers["authorization"])
        return gitea(request)

    with agent_session(mock_client(handler)) as agent:
        tokens = agent.op("gitea_read", "UserGetTokens", username="me", password="secret")

    assert [token["id"] for token in tokens] == [*range(70)]
    assert credentials == {f"Basic {base64.b64encode(b'me:secret').decode()}"}


@pytest.mark.parametrize(
    ("operation", "page", "limit", "size"),
    [
        ("AdminSearchUsers", "absent after the last. Omit for the whole list.", "with `page` only", 50),
        ("IssueListIssues", "answers {items, next}", "by default at 50", 20),
        ("GetTree", "The answer has `next`", "by default at 1000", 1000),
        ("IssueGetCommentsAndTimeline", "always there, because Gitea does not tell the end", "50", 50),
    ],
)
def test_the_page_inputs_say_what_comes_back(operation: str, page: str, limit: str, size: int) -> None:
    with agent_session(mock_client(lambda r: httpx2.Response(500))) as agent:
        seen = agent.op(TABLE[operation]["group"], "schema", op=operation)["properties"]

    shown = seen.get("limit") or seen["per_page"]
    assert page.lower() in seen["page"]["description"].lower()
    assert limit in shown["description"]
    assert shown["default"] == size


@pytest.mark.parametrize(
    "operation",
    [o for o in PAGED if TABLE[o].get("end") == "unknown" or o.endswith("ListStarred")],
)
def test_an_end_that_is_not_certain_is_described(operation: str) -> None:
    with agent_session(mock_client(lambda r: httpx2.Response(500))) as agent:
        text = agent.op("gitea_read", "schema", op=operation)["description"]

    assert "The end is not certain." in text
