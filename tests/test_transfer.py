"""Transfer: a call through the dispatcher sends each value where the spec wants it, and no more.

The calls and the expected requests are built from the spec, without the generated files.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote

import httpx2
import pytest
from conftest import AgentSimulator, agent_session, mock_client
from mcp.server.mcpserver.exceptions import ToolError
from spec import (
    TABLE,
    Input,
    empty_answer,
    endpoint_of,
    fields_of,
    is_paged,
    open_inputs,
    resolve,
)

from gitea_mcp.config import set_allow_public

Case = tuple[dict[str, Any], dict[str, Any]]


@pytest.fixture(autouse=True)
def _public_repos_allowed() -> Iterator[None]:
    set_allow_public(True)
    yield
    set_allow_public(False)


def _object(fields: list[Input], mode: str) -> Case:
    """The object a caller passes and the one Gitea must get."""
    given, sent = {}, {}
    for field in fields:
        if field.required or mode != "required":
            given[field.name], sent[field.wire] = _value(field.schema, field.encoding, mode)
    return given, sent


def _value(schema: dict[str, Any], encoding: str | None, mode: str) -> tuple[Any, Any]:
    _, target = resolve(schema)
    if "properties" in target:
        return _object(fields_of(schema), mode)
    if target["type"] == "array":
        if mode == "falsy":
            return [], []
        given, sent = _value(target["items"], encoding, mode)
        return [given, given], [sent, sent]
    if "enum" in target:
        return (target["enum"][-1],) * 2
    if target.get("format") == "date-time":
        return ("2026-01-02T03:04:05+03:00",) * 2
    falsy = {"string": "", "integer": target.get("minimum", 0), "boolean": False}
    full = {"string": "a/b ?&=#%", "integer": 7, "boolean": True}
    value = (falsy if mode == "falsy" else full)[target["type"]]
    return value, base64.b64encode(value.encode()).decode() if encoding else value


def _text(value: Any) -> str:
    return json.dumps(value) if isinstance(value, bool) else str(value)


def _call(operation: str, params: dict[str, Any]) -> httpx2.Request:
    endpoint, requests = endpoint_of(operation), []
    # The spec declares one entry, but Gitea answers for a directory with a list.
    answer = [] if operation == "RepoGetDirContents" else empty_answer(endpoint)

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, json=answer)

    with agent_session(mock_client(handler)) as agent:
        agent.text(TABLE[operation]["group"], operation, **params)
    (request,) = requests
    return request


@pytest.mark.parametrize("mode", ["full", "falsy", "required"])
@pytest.mark.parametrize("operation", TABLE)
def test_values_reach_their_places(operation: str, mode: str) -> None:
    endpoint = endpoint_of(operation)
    params: dict[str, Any] = {}
    path, query, body = endpoint.path, {}, {}
    for field in open_inputs(operation):
        if not field.required and mode == "required":
            continue
        # Nothing falsy names a thing in a path, and an empty list cannot be sent in a query.
        many = field.schema.get("type") == "array"
        own_mode = "full" if field.place == "path" or (field.place == "query" and many) else mode
        given, sent = _value(field.schema, field.encoding, own_mode)
        params[field.name] = given
        if field.place == "path":
            path = path.replace(f"{{{field.wire}}}", quote(str(sent), safe=""))
        elif field.place == "query":
            query[field.wire] = [_text(item) for item in (sent if many else [sent])]
        else:
            body[field.wire] = sent
    row = TABLE[operation]
    body |= {wire: json.loads(value) for wire, value in row.get("fixed", {}).items()}
    if mode == "full":
        params |= {name: extra["default"] for name, extra in row.get("extra", {}).items()}
    if is_paged(endpoint) and "page" not in params:
        query = {"limit": [str(row.get("page_size", 50))], "page": ["1"]}

    request = _call(operation, params)

    assert request.method == endpoint.method
    assert request.url.raw_path.decode().partition("?")[0] == f"/api/v1{path}"
    assert {name: request.url.params.get_list(name) for name in request.url.params} == query
    has_body = any(p["in"] == "body" for p in endpoint.raw.get("parameters", []))
    assert (json.loads(request.content) if request.content else None) == (body if has_body else None)


@pytest.fixture(scope="module")
def offline() -> Iterator[AgentSimulator]:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError(f"a refused call reached Gitea: {request.url}")

    with agent_session(mock_client(refuse)) as agent:
        yield agent


@pytest.mark.parametrize("operation", TABLE)
def test_null_is_refused_unless_gitea_gives_it_a_meaning(
    offline: AgentSimulator, operation: str
) -> None:
    fields = open_inputs(operation)
    params, _ = _object(fields, "required")
    for field in fields:
        if not field.nullable:
            with pytest.raises(ToolError, match=rf"- {field.name} - Input should be"):
                offline.text(TABLE[operation]["group"], operation, **params | {field.name: None})


def test_an_empty_list_in_a_query_is_refused(offline: AgentSimulator) -> None:
    with pytest.raises(ToolError, match="labels: an empty list cannot be sent; omit it"):
        offline.text("gitea_read", "RepoListPullRequests", owner="me", repo="proj", labels=[])
