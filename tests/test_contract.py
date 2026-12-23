"""Completeness: every input of Gitea's spec is offered to agents or closed for a written reason.

It compares the spec with what an MCP session answers to `schema`, not with the generated files.
"""

from __future__ import annotations

import textwrap
import warnings
from collections.abc import Iterator
from typing import Any

import httpx2
import pytest
from conftest import AgentSimulator, agent_session, mock_client
from spec import (
    ENDPOINTS,
    TABLE,
    Input,
    endpoint_of,
    fields_of,
    inputs_of,
    open_inputs,
    resolve,
)
from test_swagger_conformance import endpoints_reached


@pytest.fixture(scope="module")
def offline() -> Iterator[AgentSimulator]:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError(f"a description must not call Gitea: {request.url}")

    with agent_session(mock_client(refuse)) as agent:
        yield agent


def _object(where: str, seen: dict[str, Any], fields: list[Input], defs: Any) -> list[str]:
    """What agents see of an object against its fields in the spec."""
    problems = []
    offered, expected = seen["properties"], {field.name: field for field in fields}
    if seen.get("additionalProperties") is not False:
        problems.append(f"{where}: accepts unknown inputs")
    problems += [f"{where}.{name}: missing" for name in expected.keys() - offered.keys()]
    problems += [f"{where}.{name}: not in the spec" for name in offered.keys() - expected.keys()]
    for name in expected.keys() & offered.keys():
        field, shown = expected[name], offered[name]
        if (name in seen.get("required", [])) != field.required:
            problems.append(f"{where}.{name}: required should be {field.required}")
        if ("anyOf" in shown) != field.nullable:
            problems.append(f"{where}.{name}: nullable should be {field.nullable}")
        problems += _type(f"{where}.{name}", shown.get("anyOf", [shown])[0], field.schema, defs)
    return problems


def _type(where: str, seen: dict[str, Any], schema: dict[str, Any], defs: Any) -> list[str]:
    if "$ref" in seen:
        seen = defs[seen["$ref"].rsplit("/", 1)[1]]
    _, target = resolve(schema)
    if "properties" in target:
        return _object(where, seen, fields_of(schema), defs)
    if seen.get("type") != target["type"]:
        return [f"{where}: is {seen.get('type')}, the spec has {target['type']}"]
    if target["type"] == "array":
        return _type(f"{where}[]", seen["items"], target["items"], defs)
    date = target.get("format") if target.get("format") == "date-time" else None
    limits = {"enum": target.get("enum"), "minimum": target.get("minimum"), "format": date}
    return [
        f"{where}: {key} is {seen.get(key)}, the spec has {value}"
        for key, value in limits.items()
        if seen.get(key) != value
    ]


@pytest.mark.parametrize("operation", TABLE)
def test_an_operation_offers_every_input_of_its_endpoint(
    offline: AgentSimulator, operation: str
) -> None:
    row = TABLE[operation]
    known = {i.wire for i in inputs_of(endpoint_of(operation))}
    assert (row.get("closed", {}).keys() | row.get("fixed", {}).keys()) <= known
    assert all(row.get("closed", {}).values()), "a closed input needs a reason"

    schema = offline.op(row["group"], "schema", op=operation)
    for extra in row.get("extra", {}):
        del schema["properties"][extra]
    problems = _object(operation, schema, open_inputs(operation), schema.get("$defs"))

    assert not problems, "\n".join(problems)


def test_every_endpoint_has_an_operation() -> None:
    converted = {endpoint_of(operation).id for operation in TABLE}
    pending = sorted(ENDPOINTS.keys() - converted)
    by_hand = endpoints_reached()
    lost = [id_ for id_ in pending if (ENDPOINTS[id_].path, ENDPOINTS[id_].method) not in by_hand]

    assert not lost, f"no operation reaches these endpoints: {lost}"
    if pending:
        names = textwrap.fill(", ".join(pending), 100)
        warnings.warn(
            f"{len(pending)} of {len(ENDPOINTS)} endpoints are not converted yet, tools.py serves "
            f"them and their inputs are not checked for completeness:\n{names}",
            stacklevel=1,
        )
