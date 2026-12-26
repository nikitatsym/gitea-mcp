"""Transfer: a call through the dispatcher sends each value where the spec wants it, and no more.

The calls and the expected requests are built from the spec, without the generated files. Every input
of a call has a value of its own, so a binding that swaps two of them sends another request. Booleans
and closed lists have too few values for that: they take turns over the calls of the numbered modes,
each in an order of its own. test_no_two_inputs_can_change_places checks that this has worked.
"""

from __future__ import annotations

import base64
import dataclasses
import email
import json
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from itertools import count
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx2
import pytest
from conftest import AgentSimulator, agent_session, mock_client
from mcp_plinth import ToolError
from spec import (
    TABLE,
    Input,
    endpoint_of,
    fields_of,
    has_body,
    has_form,
    has_text_body,
    inputs_of,
    list_answer,
    open_inputs,
    page_defaults,
    resolve,
)

from gitea_mcp.config import set_allow_public

Mode = str | int
"""One of "full", "falsy", "required" for the needed inputs only, "other", see `_together`, or a number.

In the calls 0, 2, 4... the n-th boolean or closed list spells the number n, one digit a call. The
calls 1, 3, 5... repeat that for the others while the inputs that the rules look at let them in.
"""

TEXT = "a/b ?&=#%"
FILES = tempfile.TemporaryDirectory(prefix="gitea-mcp-tests-")

USER = "me"
"""The user of the token of the server."""

ATTACHED = "/attachments/a-uuid"
"""Where the file of an attachment is, outside the API."""

# What the server reads besides the request: before it, to refuse what Gitea would skip, the ends of
# the paths under the repository; after it, the file of an attachment.
LOOKUPS = {
    "IssueCreateIssue": {"/labels", "/milestones/{milestone}"},
    "IssueEditIssue": {"/milestones/{milestone}"},
    "IssueDownloadIssueAttachment": {ATTACHED},
    "IssueDownloadIssueCommentAttachment": {ATTACHED},
    "RepoDownloadReleaseAttachment": {ATTACHED},
    "IssueAddLabel": {"/labels"},
    "IssueListIssues": {"/labels", "/milestones"},
    "IssueReplaceLabels": {"/labels"},
    "RepoCreatePullRequest": {"", "/labels"},
    "RepoCreatePullReviewRequests": {""},
    "RepoEdit": {"", "/branches/{default_branch}"},
    "RepoEditPullRequest": {"/labels", "/milestones/{milestone}"},
}


USER_OF_THE_TOKEN = {"UserCreateToken", "UserDeleteAccessToken", "UserGetTokens"}
"""They ask Gitea for a user whom the caller has not named."""

EMPTY_ZIP = b"PK\5\6" + bytes(18)


@pytest.fixture(autouse=True)
def _public_values_are_taken() -> Iterator[None]:
    set_allow_public(True)
    yield
    set_allow_public(False)


def _steering(fields: list[Input]) -> dict[str, Any]:
    """The inputs that rules of others look at, each with the value that lets most of them in."""
    allowed = Counter(
        (other, value)
        for field in fields
        for other, values in (field.only_if | field.on_if).items()
        if values != "given"
        for value in values
    )
    return {other: value for (other, value), _ in reversed(allowed.most_common())}


def _few(schema: dict[str, Any]) -> list[Any]:
    """The values of a type that has few of them, [] for another one."""
    target = resolve(schema)[1]
    if "const" in target:
        return [target["const"]]
    return [False, True] if target.get("type") == "boolean" else target.get("enum", [])


def _chosen(fields: list[Input], mode: Mode) -> dict[str, Any]:
    """The value of each boolean and closed list among `fields`."""
    choices = {field.wire: _few(field.schema) for field in fields if _few(field.schema)}
    if isinstance(mode, int):
        digits = {
            wire: values[n // len(values) ** (mode // 2) % len(values)]
            for n, (wire, values) in enumerate(choices.items(), 1)
        }
        chosen = digits | (_steering(fields) if mode % 2 else {})
    else:
        falsy = {wire: values[0 if values == [False, True] else -1] for wire, values in choices.items()}
        full = {wire: values[-1] for wire, values in choices.items()}
        chosen = (falsy if mode == "falsy" else full) | _steering(fields)
    # hooks.py refuses to forbid both ways to update a branch, or the default one.
    if chosen.get("allow_merge_update") is False:
        chosen |= {"allow_rebase_update": True, "default_update_style": "rebase"}
    elif chosen.get("allow_rebase_update") is False:
        chosen["default_update_style"] = "merge"
    return chosen


def _together(fields: list[Input], mode: Mode, chosen: dict[str, Any]) -> list[Input]:
    """The inputs of a call in this mode that the rules let in side by side.

    Of two that exclude each other, "other" has the one that the other modes leave out.
    """
    passed = {field.wire for field in fields if field.required or mode != "required"}

    def met(conditions: dict[str, Any]) -> bool:
        return all(
            other in passed and (values == "given" or chosen[other] in values)
            for other, values in conditions.items()
        )

    def let_in(field: Input) -> bool:
        is_on = chosen.get(field.wire, True)
        return met(field.on_if if field.on_if and is_on else field.only_if)

    needed = {field.wire for field in fields if field.needed_if and met(field.needed_if) or field.brief == "always"}
    passed |= needed
    # Without one input the next one may be out of place too.
    while out := {field.wire for field in fields if field.wire in passed and not let_in(field)}:
        passed -= out
    for field in fields:
        if field.wire in passed and field.not_with & passed:
            passed -= field.not_with if mode == "other" else {field.wire}
    # An input of the path and one of the body can have the same name in Gitea.
    can_miss = {field.name for field in fields if not (field.required or field.wire in needed)}
    return [f for f in fields if f.wire in passed and not (mode == "required" and f.name in can_miss)]


class _Values:
    """Values for the inputs of one call: what the caller passes and what Gitea must get."""

    def __init__(self, mode: Mode) -> None:
        self._mode = mode
        self._numbers = count(101)

    def of(self, fields: list[Input]) -> Iterator[tuple[Input, Any, Any]]:
        chosen = _chosen(fields, self._mode)
        for field in _together(fields, self._mode, chosen):
            if field.wire in chosen:
                yield field, chosen[field.wire], chosen[field.wire]
                continue
            if field.brief:
                text = f"<brief>{next(self._numbers)}</brief> {TEXT}"
                yield field, text, text
                continue
            # Nothing falsy names a thing in a path, and an empty list cannot be sent in a query.
            is_list = field.schema.get("type") == "array"
            needed = field.empty or field.every_key or field.place == "path"
            falsy = self._mode == "falsy" and not (needed or (field.place == "query" and is_list))
            yield field, *self._value(field.schema, field.encoding, falsy)

    def _value(self, schema: dict[str, Any], encoding: str | None, falsy: bool) -> tuple[Any, Any]:
        _, target = resolve(schema)
        if "properties" in target:
            rows = list(self.of(fields_of(schema)))
            return {f.name: given for f, given, _ in rows}, {f.wire: sent for f, _, sent in rows}
        if "anyOf" in target:
            return self._value(target["anyOf"][0], encoding, falsy)
        number = next(self._numbers)
        if target["type"] == "file":
            return _file(number, b"" if falsy else f"\r\n--\0\xff{number}".encode("latin-1"), encoding)
        if target["type"] == "array":
            items = [] if falsy else [self._value(target["items"], encoding, falsy) for _ in range(2)]
            return [given for given, _ in items], [sent for _, sent in items]
        if target["type"] == "object":
            keys = target.get("propertyNames", {"enum": [f"key{number}"]})["enum"]
            values = [self._value(target["additionalProperties"], encoding, falsy) for _ in keys]
            pairs = {} if falsy else dict(zip(keys, values, strict=True))
            return {k: given for k, (given, _) in pairs.items()}, {k: sent for k, (_, sent) in pairs.items()}
        if "enum" in target:
            value = target["enum"][number % len(target["enum"])]
        elif target.get("format") == "date-time":
            zone = timezone(timedelta(hours=3))
            value = (datetime(2026, 1, 2, 3, 4, 5, tzinfo=zone) + timedelta(minutes=number)).isoformat()
        elif target.get("format") == "date":
            value = (date(2026, 1, 2) + timedelta(days=number)).isoformat()
        elif target["type"] == "integer":
            value = target.get("minimum", 0) if falsy else number
        else:
            assert target["type"] == "string"
            value = "" if falsy else f"{TEXT}{number}"
        return value, base64.b64encode(value.encode()).decode() if encoding else value


def _file(number: int, content: bytes, encoding: str | None) -> tuple[dict[str, str], Any]:
    path = Path(FILES.name) / f'"{number}" \u00e9.txt'
    path.write_bytes(content)
    return {"file": path.as_uri()}, base64.b64encode(content).decode() if encoding else content


def _text(value: Any) -> str:
    return json.dumps(value) if isinstance(value, bool) else str(value)


@dataclasses.dataclass
class Case:
    """A call and the request that it must make."""

    path: str
    params: dict[str, Any] = dataclasses.field(default_factory=dict)
    query: dict[str, list[str]] = dataclasses.field(default_factory=dict)
    body: dict[str, Any] = dataclasses.field(default_factory=dict)
    sent: dict[str, Any] = dataclasses.field(default_factory=dict)
    """What is sent for each input, by the name that the caller knows."""


def _case(operation: str, mode: Mode) -> Case:
    endpoint, row = endpoint_of(operation), TABLE[operation]
    case = Case(endpoint.path)
    for field, given, sent in _Values(mode).of(open_inputs(operation)):
        case.params[field.name], case.sent[field.name] = given, sent
        if field.place == "path":
            case.path = case.path.replace(f"{{{field.wire}}}", quote(str(sent), safe=""))
        elif field.place == "query":
            case.query[field.wire] = [_text(item) for item in (sent if isinstance(sent, list) else [sent])]
        else:
            case.body[field.wire] = sent
    for field in open_inputs(operation):
        if field.name in case.params:
            continue
        if field.filled:
            value = USER if operation in USER_OF_THE_TOKEN else case.params[field.wire]
            case.path = case.path.replace(f"{{{field.wire}}}", value)
            case.body |= {field.wire: value} if field.place == "body" else {}
        elif field.place == "path":
            case.path = case.path.replace(f"/{{{field.wire}}}", "")
        elif field.default is not None:
            case.body[field.wire] = field.default
    places = {field.wire: field.place for field in inputs_of(endpoint)}
    for wire, value in row.get("fixed", {}).items():
        if places[wire] == "query":
            case.query[wire] = [value]
        else:
            case.body[wire] = json.loads(value)
    defaults = {name: [str(value)] for name, value in page_defaults(operation).items()}
    case.query = defaults | case.query
    if has_form(endpoint) and "name" not in case.query:
        case.query["name"] = [Path.from_uri(case.params["attachment"]["file"]).name]
    if operation == "RepoGetAllCommits" and case.query.get("path", [""]) != [""]:
        case.query["limit"] = ["50"]  # the size of a page that Gitea serves then
    if mode == "full":
        case.params |= {n: extra["default"] for n, extra in row.get("extra", {}).items() if "default" in extra}
    return case


def _most_choices(fields: list[Input]) -> int:
    """How many booleans and closed lists stand side by side, here or in a nested object."""
    nested = [_most_choices(inner) for field in fields if (inner := _nested(field))]
    return max([sum(1 for field in fields if _few(field.schema)), *nested])


def _nested(field: Input) -> list[Input]:
    """The fields of the object, or of the objects of the list, that the input takes."""
    target = resolve(field.schema)[1]
    schema = target["items"] if target.get("type") == "array" else field.schema
    return fields_of(schema) if "properties" in resolve(schema)[1] else []


def _modes(operation: str) -> list[Mode]:
    fields = open_inputs(operation)
    other: list[Mode] = ["other"] if any(field.not_with for field in fields) else []
    choices = _most_choices(fields)
    # Enough digits for every number to have a 0 too.
    digits = (choices + 1).bit_length() if choices else 0
    return ["full", "falsy", "required", *other, *range(0, 2 * digits, 1 if _steering(fields) else 2)]


def _alike(where: str, names: dict[str, Input], objects: list[dict[str, Any]]) -> list[str]:
    """The inputs that a call could swap without a change in any of the sent `objects`."""
    same = defaultdict(list)
    for name in names:
        same[repr([sent.get(name, ...) for sent in objects])].append(name)
    problems = [f"{where}: {alike}" for alike in same.values() if len(alike) > 1]
    for name, field in names.items():
        if inner := _nested(field):
            values = [sent[name] for sent in objects if name in sent]
            rows = [row for value in values for row in (value if isinstance(value, list) else [value])]
            problems += _alike(f"{where}.{name}", {f.wire: f for f in inner}, rows)
    return problems


@pytest.mark.parametrize("operation", TABLE)
def test_no_two_inputs_can_change_places(operation: str) -> None:
    """For any two inputs, a call of test_values_reach_their_places sends different values."""
    sent = [_case(operation, mode).sent for mode in _modes(operation)]
    problems = _alike(operation, {field.name: field for field in open_inputs(operation)}, sent)

    assert not problems, "\n".join(problems)


def _found(end: str, params: dict[str, Any]) -> Any:
    """Gitea's answer to a lookup, in which the values of the call exist."""
    if end == "/api/v1/user":
        return {"login": USER}
    if end.startswith("/milestones/"):
        return {"id": params["milestone"]}
    if end not in ("/labels", "/milestones"):
        return {"mirror": True, "empty": False, "owner": {"type": "Organization"}}
    asked = params[end[1:]]
    names = asked.split(",") if isinstance(asked, str) else asked
    return [{"id": name, "name": str(name), "title": name, "exclusive": False} for name in names]


def _call(
    operation: str, params: dict[str, Any], method: str, path: str
) -> tuple[httpx2.Request, set[str]]:
    """The request for `method` and `path` that the call makes, and the lookups beside it."""
    requests: list[httpx2.Request] = []
    lookups: set[str] = set()
    # The spec declares one entry, but Gitea answers for a directory with a list.
    link = f"https://root-url.example.com{ATTACHED}"
    answer = list_answer(operation, [], truncated=False, browser_download_url=link)
    answer = [] if operation == "RepoGetDirContents" else answer
    answer = {"sha": "1", "size": 0, "content": ""} if operation == "GetBlob" else answer
    as_file = {"Content-Disposition": "attachment; filename=a"}

    def handler(request: httpx2.Request) -> httpx2.Response:
        asked = request.url.raw_path.decode().partition("?")[0]
        assert request.url.host == "gitea.example.com"
        if (request.method, asked) == (method, path):
            requests.append(request)
            if TABLE[operation].get("response") == "bytes":
                return httpx2.Response(200, content=EMPTY_ZIP)
            return httpx2.Response(200, json=answer, headers=as_file)
        assert request.method == "GET", f"{request.method} {asked} instead of {method} {path}"
        if asked == ATTACHED:
            lookups.add(asked)
            return httpx2.Response(200, content=b"x", headers=as_file)
        repo = "" if operation in USER_OF_THE_TOKEN else "/".join(path.split("/")[:6])
        assert asked.startswith(repo), f"GET {asked} instead of {method} {path}"
        lookups.add(asked.removeprefix(repo))
        found = _found(asked.removeprefix(repo), params)
        return httpx2.Response(200, json=found, headers={"X-Total-Count": str(len(found))})

    with agent_session(mock_client(handler)) as agent:
        agent.text(TABLE[operation]["group"], operation, **params)
    # Gitea does not tell where such a list ends, so a few pages past an empty one are read too.
    looks_ahead = TABLE[operation].get("end") == "unknown" and "page" not in params
    assert len(requests) == (3 if looks_ahead else 1)
    return requests[0], lookups


def _form(request: httpx2.Request) -> dict[str, bytes]:
    """The files of a form by the names of their fields."""
    head = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
    parts = email.message_from_bytes(head + request.content).get_payload()
    fields = [(part.get_param("name", header="content-disposition"), part) for part in parts]
    return {name: part.get_payload(decode=True) for name, part in fields}


@pytest.mark.parametrize(
    ("operation", "mode"), [(operation, mode) for operation in TABLE for mode in _modes(operation)]
)
def test_values_reach_their_places(operation: str, mode: Mode) -> None:
    endpoint, case = endpoint_of(operation), _case(operation, mode)

    request, lookups = _call(operation, case.params, endpoint.method, f"/api/v1{case.path}")

    names = {name: quote(str(value), safe="") for name, value in case.params.items() if isinstance(value, str | int)}
    asked = {end.format_map(defaultdict(str, names)) for end in LOOKUPS.get(operation, ())}
    if operation in USER_OF_THE_TOKEN:
        assert lookups == (set() if "username" in case.params else {"/api/v1/user"})
    else:
        assert lookups == asked if mode == "full" else lookups <= asked
    query = {name: request.url.params.get_list(name) for name in request.url.params}
    assert query == case.query
    if has_text_body(endpoint):
        assert request.headers["content-type"] == "text/plain"
        assert request.content.decode() == case.body["body"]
    elif has_form(endpoint):
        assert _form(request) == case.body
    else:
        sent = json.loads(request.content) if request.content else None
        assert sent == (case.body if has_body(endpoint) else None)


@pytest.mark.parametrize("operation", TABLE)
def test_null_is_refused_unless_gitea_gives_it_a_meaning(
    offline: AgentSimulator, operation: str
) -> None:
    params = _case(operation, "required").params
    for field in open_inputs(operation):
        if not field.nullable:
            with pytest.raises(ToolError, match=rf"  - {field.name}(\.\S+)* - Input should be"):
                offline.text(TABLE[operation]["group"], operation, **params | {field.name: None})


def test_an_empty_list_in_a_query_is_refused(offline: AgentSimulator) -> None:
    with pytest.raises(ToolError, match="^labels: an empty list cannot be sent; omit it"):
        offline.text("gitea_read", "RepoListPullRequests", owner="me", repo="proj", labels=[])


def test_an_omitted_last_segment_of_a_path_is_left_out() -> None:
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, json={})

    with agent_session(mock_client(handler)) as agent:
        agent.text("gitea_read", "RepoGetContentsExt", owner="me", repo="proj")

    assert [r.url.path for r in requests] == ["/api/v1/repos/me/proj/contents-ext"]
