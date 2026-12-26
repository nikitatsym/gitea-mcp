"""Completeness: every endpoint and input of Gitea's spec is offered to agents or closed for a written reason.

It compares the spec with what an MCP session answers to `schema`, not with the generated files.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterator
from typing import Any

import pytest
from conftest import AgentSimulator
from mcp_plinth import ROOT
from mcp_plinth.files import file_schema
from mcp_plinth.operation import shown_schema
from spec import (
    CLOSED,
    ENDPOINTS,
    SPEC,
    TABLE,
    Input,
    endpoint_of,
    endpoints_of,
    fields_of,
    inputs_of,
    open_inputs,
    resolve,
)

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
        required = field.required or limit.get("required", False) or field.brief == "always"
        if (name in seen.get("required", [])) != required:
            problems.append(f"{where}.{name}: required should be {required}")
        const = limit.get("is", field.schema.get("const"))
        if shown.get("const") != const:
            problems.append(f"{where}.{name}: const should be {const}")
        # Those of a list in pages are the server's own, see test_lists.py.
        if shown.get("default") != field.default and name not in ("page", "limit", "per_page"):
            problems.append(f"{where}.{name}: default should be {field.default}")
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
    yield f"Default: {field.filled}" if field.filled else ""
    yield "a <brief>summary</brief> of at most 100 characters" if field.brief else ""
    for conditions in (field.needed_if, field.only_if, field.on_if):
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

    schema = offline.schema(row["group"], operation)
    for extra in row.get("extra", {}):
        del schema["properties"][extra]
    problems = _object(operation, schema, open_inputs(operation), schema.get("$defs"))

    assert not problems, "\n".join(problems)


def test_with_allow_public_the_schemas_leave_the_choice(monkeypatch) -> None:
    monkeypatch.setattr(config, "_allow_public", True)
    limited = {name for name in TABLE if any(i.unless_public for i in open_inputs(name))}
    problems = []
    for operation in load(groups | {ROOT.name: ROOT}):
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


def test_every_endpoint_has_an_operation_or_is_closed_and_only_the_waits_have_no_endpoint() -> None:
    served = {endpoint.id for operation in TABLE for endpoint in endpoints_of(operation)}
    closed = {endpoint_of(name).id for name in CLOSED}

    assert served | closed == ENDPOINTS.keys()
    assert served & closed == set()
    assert all(CLOSED.values())
    assert {operation.name for operation in server.operations} == TABLE.keys() | {"WorkflowRunsWait"}


def test_two_endpoints_of_one_operation_differ_by_the_last_input_of_the_path() -> None:
    pairs = {name: endpoints_of(name) for name in TABLE if "also" in TABLE[name]}

    assert pairs.keys() == {"RepoListGitRefs"}
    for longer, shorter in pairs.values():
        *rest, last = inputs_of(longer)
        assert (longer.method, longer.path) == (shorter.method, f"{shorter.path}/{{{last.wire}}}")
        assert ([field.wire for field in inputs_of(shorter)], last.required) == ([f.wire for f in rest], False)


def test_descriptions_name_only_operations_that_exist(offline: AgentSimulator) -> None:
    """Also those in the inputs, whose advice an agent gets with an error."""
    verbs = {re.findall("[A-Z][a-z]+", operation.name)[0] for operation in server.operations if operation.name[0].isupper()}
    likely = re.compile(rf"\b(?:{'|'.join(sorted(verbs))})[A-Z]\w+")
    # Gitea's own words may look like the names of operations.
    names = {operation.name for operation in server.operations} | set(likely.findall(json.dumps(SPEC)))
    schemas = {o.name: json.dumps(offline.schema(o.group.name, o.name)) for o in server.operations}
    texts = {o.name: o.doc + " ".join(["", *re.findall(r'"description": "(.*?)(?<!\\\\)"', schemas[o.name])]) for o in server.operations}

    unknown = {name: set(likely.findall(text)) - names for name, text in texts.items()}
    assert {name: words for name, words in unknown.items() if words} == {}
