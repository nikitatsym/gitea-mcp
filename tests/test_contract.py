"""Completeness: every input of Gitea's spec is offered to agents or closed for a written reason.

It compares the spec with what an MCP session answers to `schema`, not with the generated files.
"""

from __future__ import annotations

import textwrap
import warnings
from collections import Counter
from collections.abc import Iterator
from typing import Any

import pytest
from conftest import AgentSimulator
from mcp_plinth.files import file_schema
from mcp_plinth.operation import shown_schema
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

from gitea_mcp import config
from gitea_mcp.core import groups
from gitea_mcp.operations import load
from gitea_mcp.server import server


def _object(
    where: str, seen: dict[str, Any], fields: list[Input], defs: Any, public: bool = False
) -> list[str]:
    """What agents see of an object against its fields in the spec; `public` if --allow-public is on."""
    problems = []
    offered, expected = seen["properties"], {field.name: field for field in fields}
    if seen.get("additionalProperties") is not False:
        problems.append(f"{where}: accepts unknown inputs")
    problems += [f"{where}.{name}: missing" for name in expected.keys() - offered.keys()]
    problems += [f"{where}.{name}: not in the spec" for name in offered.keys() - expected.keys()]
    for name in expected.keys() & offered.keys():
        field, shown = expected[name], offered[name]
        limit = {} if public else field.unless_public
        required = field.required or limit.get("required", False)
        if (name in seen.get("required", [])) != required:
            problems.append(f"{where}.{name}: required should be {required}")
        if shown.get("const") != limit.get("is"):
            problems.append(f"{where}.{name}: const should be {limit.get('is')}")
        null = {"type": "null"}
        if (null in shown.get("anyOf", ())) != field.nullable:
            problems.append(f"{where}.{name}: nullable should be {field.nullable}")
        elif field.nullable:
            (shown,) = (option for option in shown["anyOf"] if option != null)
        problems += _type(f"{where}.{name}", shown, field.schema, defs)
        told = offered[name].get("description", "")
        problems += [f"{where}.{name}: does not tell {t!r}" for t in _to_tell(field) if t not in told]
        if ("without --allow-public" in told) != bool(limit):
            problems.append(f"{where}.{name}: tells a wrong thing of --allow-public")
    return problems


def _to_tell(field: Input) -> Iterator[str]:
    """What the description must say of the limits that a caller cannot see in the types."""
    yield field.empty
    yield field.every_key
    yield f"At most {field.max_bytes} bytes" if field.max_bytes else ""
    yield from field.schema.get("propertyNames", {}).get("enum", ())
    yield from field.not_with
    for conditions in (field.needed_if, field.only_if):
        for other, values in conditions.items():
            yield f"{other} is {'given' if values == 'given' else ''}"
            yield from () if values == "given" else (str(value).lower() for value in values)


def _type(where: str, seen: dict[str, Any], schema: dict[str, Any], defs: Any) -> list[str]:
    if "$ref" in seen:
        seen = defs[seen["$ref"].rsplit("/", 1)[1]]
    _, target = resolve(schema)
    if "properties" in target:
        return _object(where, seen, fields_of(schema), defs)
    if target["type"] == "file":
        return [] if seen == file_schema() else [f"{where}: does not take a file, but {seen}"]
    date = target.get("format") if target.get("format") in ("date-time", "date") else None
    limits = {key: target.get(key) for key in _LIMITS} | {"format": date}
    problems = [
        f"{where}: {key} is {seen.get(key)}, the spec has {value}"
        for key, value in limits.items()
        if seen.get(key) != value
    ]
    if "anyOf" in target:
        options = seen.get("anyOf", [])
        if len(options) != len(target["anyOf"]):
            return [*problems, f"{where}: takes {options}, the amendment says {target['anyOf']}"]
        for option, wanted in zip(options, target["anyOf"], strict=True):
            problems += _type(where, option, wanted, defs)
    elif seen.get("type") != target["type"]:
        problems.append(f"{where}: is {seen.get('type')}, the spec has {target['type']}")
    elif target["type"] == "array":
        problems += _type(f"{where}[]", seen["items"], target["items"], defs)
    elif target["type"] == "object":
        if seen.get("required") != target.get("required"):
            problems.append(f"{where}: the needed keys are {seen.get('required')}")
        values = seen.get("additionalProperties") or {}
        problems += _type(f"{where}{{}}", values, target["additionalProperties"], defs)
    return problems


_LIMITS = ("enum", "propertyNames", "minimum", "minLength", "minItems", "minProperties")


@pytest.mark.parametrize("operation", TABLE)
def test_an_operation_offers_every_input_of_its_endpoint(
    offline: AgentSimulator, operation: str
) -> None:
    row = TABLE[operation]
    known = {i.wire for i in inputs_of(endpoint_of(operation))}
    assert (row.get("closed", {}).keys() | row.get("fixed", {}).keys()) <= known
    assert all(row.get("closed", {}).values()), "a closed input needs a reason"
    deprecated = [i.wire for i in open_inputs(operation) if i.deprecated]
    assert not deprecated, f"Gitea deprecates {deprecated}: close them, naming what to use"

    schema = offline.op(row["group"], "schema", op=operation)
    for extra in row.get("extra", {}):
        del schema["properties"][extra]
    problems = _object(operation, schema, open_inputs(operation), schema.get("$defs"))

    assert not problems, "\n".join(problems)


def test_with_allow_public_the_schemas_leave_the_choice(monkeypatch) -> None:
    monkeypatch.setattr(config, "_allow_public", True)
    limited = {name for name in TABLE if any(i.unless_public for i in open_inputs(name))}
    problems = []
    for operation in load(groups):
        if operation.name in limited:
            schema = shown_schema(operation.params)
            fields = open_inputs(operation.name)
            problems += _object(operation.name, schema, fields, schema.get("$defs"), public=True)

    assert limited == {
        "AdminCreateOrg", "AdminCreateRepo", "CreateCurrentUserRepo", "CreateOrgRepo",
        "CreateOrgRepoDeprecated", "GenerateRepo", "OrgCreate", "OrgEdit", "RepoEdit", "RepoMigrate",
    }
    assert not problems, "\n".join(problems)


def test_names_differ_by_more_than_their_case() -> None:
    """The handwritten operations too, which the generator does not see."""
    names = Counter(operation.name.lower() for operation in server.operations)

    assert [name for name, count in names.items() if count > 1] == []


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
