"""The generator: its output is up to date, and what it does not understand stops it."""

from __future__ import annotations

import copy
import functools
import json
from typing import Any

import generate
import httpx2
import pytest
from conftest import mock_client

from gitea_mcp import operations
from gitea_mcp.core import gitea_write, groups

SPEC: dict[str, Any] = {
    "paths": {
        "/things/{id}": {
            "post": {
                "operationId": "thingEdit",
                "summary": "Edit a thing",
                "parameters": [
                    {"name": "id", "in": "path", "type": "integer", "required": True},
                    {"name": "skip-to", "in": "query", "type": "string"},
                    {"name": "body", "in": "body", "schema": {"$ref": "#/definitions/ThingOption"}},
                ],
                "responses": {"204": {"description": "done"}},
            }
        }
    },
    "definitions": {
        "ThingOption": {
            "type": "object",
            "required": ["id"],
            "properties": {
                "id": {"type": "integer", "format": "int64"},
                "not": {"type": "boolean"},
                "note": {"type": "string"},
            },
        }
    },
    "responses": {},
}
ROW = {"ThingEdit": {"group": "gitea_write"}}


def _generate(table: dict[str, Any], amendments: dict[str, Any], spec: Any = SPEC) -> Any:
    spec = copy.deepcopy(spec)
    generate.amend(spec, amendments)
    return generate.Generator(spec).run(table)


def _spec_with(change: dict[str, Any]) -> dict[str, Any]:
    spec = copy.deepcopy(SPEC)
    spec["definitions"]["ThingOption"]["properties"]["note"] = change
    return spec


def test_the_generated_files_are_up_to_date() -> None:
    old = [path.name for path, text in generate.generate().items() if path.read_text() != text]

    assert not old, f"{old} differ from what the spec and the tables give; run ./dev.py generate"


def test_names_that_python_or_the_request_forbid_are_changed_and_null_is_sent(monkeypatch) -> None:
    contract, binding = _generate(
        ROW, {"ThingOption": {"note": {"nullable": True, "reason": "null deletes the note"}}}
    )
    monkeypatch.setattr(operations, "BEFORE", {})
    monkeypatch.setattr(operations, "AFTER", {})
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(204)

    monkeypatch.setattr(operations, "get_client", functools.partial(mock_client, handler))
    (operation,) = operations.build(contract, binding, {"gitea_write": gitea_write})
    params = operation.params(id=1, body_id=2, not_=False, note=None, skip_to="x")
    operation.run(**dict(params))

    assert str(requests[0].url).endswith("/api/v1/things/1?skip-to=x")
    assert json.loads(requests[0].content) == {"id": 2, "not": False, "note": None}


@pytest.mark.parametrize(
    ("schema", "message"),
    [
        ({"type": "string", "format": "duration"}, "unknown type 'string', format 'duration'"),
        ({"type": "string", "pattern": "^a"}, r"unknown keys \['pattern'\]"),
        ({"type": "object"}, "unknown type 'object'"),
    ],
)
def test_an_unknown_form_stops_the_generator_and_is_named(schema, message) -> None:
    with pytest.raises(generate.Refused, match=rf"^ThingEdit\.note: {message}"):
        _generate(ROW, {}, _spec_with(schema))


@pytest.mark.parametrize(
    ("amendment", "message"),
    [
        ({"required": False, "reason": "r"}, "`required` changes nothing"),
        ({"required": True}, "no reason"),
        ({"max": 3, "reason": "r"}, "unknown keys"),
    ],
)
def test_an_amendment_must_change_something_for_a_reason(amendment, message) -> None:
    with pytest.raises(generate.Refused, match=rf"^amendment ThingOption\.note: {message}"):
        _generate(ROW, {"ThingOption": {"note": amendment}})


@pytest.mark.parametrize(
    ("row", "message"),
    [
        ({"group": "gitea_reed"}, "unknown group"),
        ({"group": "gitea_write", "closed": {"gone": "r"}}, r"no such inputs .*\['gone'\]"),
        ({"group": "gitea_write", "closed": {"id": "r"}}, "a required input cannot be closed"),
        ({"group": "gitea_write", "page_size": 20}, "the endpoint does not serve pages"),
    ],
)
def test_a_row_that_does_not_fit_the_spec_is_refused(row, message) -> None:
    with pytest.raises(generate.Refused, match=f"ThingEdit.*{message}"):
        _generate({"ThingEdit": row}, {})


def test_a_hook_of_an_unknown_operation_stops_the_server(monkeypatch) -> None:
    monkeypatch.setitem(operations.AFTER, "RepoSerch", [])

    with pytest.raises(RuntimeError, match=r"hooks of unknown operations: \['RepoSerch'\]"):
        operations.load(groups)
