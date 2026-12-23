"""Gitea's spec as the tests read it.

Nothing here comes from codegen/generate.py: a mistake there must not hide from its checks.
"""

from __future__ import annotations

import json
import keyword
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CODEGEN = Path(__file__).resolve().parent.parent / "codegen"

SPEC: dict[str, Any] = json.loads((CODEGEN / "swagger.v1.json").read_text("utf-8"))
TABLE: dict[str, Any] = tomllib.loads((CODEGEN / "operations.toml").read_text("utf-8"))
AMENDMENTS: dict[str, Any] = tomllib.loads((CODEGEN / "amendments.toml").read_text("utf-8"))

# Names of inputs that are words of the Thrift grammar.
_THRIFT = {"binary", "service"}


@dataclass(frozen=True)
class Endpoint:
    id: str
    method: str
    path: str
    raw: dict[str, Any]


@dataclass(frozen=True)
class Input:
    """An input of an endpoint or a field of an object, with the amendments applied."""

    name: str
    wire: str
    place: str
    schema: dict[str, Any]
    required: bool
    nullable: bool
    encoding: str | None


ENDPOINTS = {
    raw["operationId"]: Endpoint(raw["operationId"], method.upper(), path, raw)
    for path, methods in SPEC["paths"].items()
    for method, raw in methods.items()
}


def endpoint_of(operation: str) -> Endpoint:
    if named := TABLE[operation].get("endpoint"):
        return ENDPOINTS[named]
    return next(e for e in ENDPOINTS.values() if e.id.lower() == operation.lower())


def resolve(schema: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The name of the definition, if the schema refers to one, and the schema itself."""
    name = ""
    while "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[1]
        schema = SPEC["definitions"][name]
    return name, schema


def _input(owner: str, wire: str, place: str, schema: dict[str, Any], required: bool) -> Input:
    amended = AMENDMENTS.get(owner, {}).get(wire, {})
    name = wire.replace("-", "_")
    if keyword.iskeyword(name) or name in _THRIFT:
        name += "_"
    return Input(
        name=name,
        wire=wire,
        place=place,
        schema=schema,
        required=amended.get("required", required),
        nullable=amended.get("nullable", False),
        encoding=amended.get("encoding"),
    )


def fields_of(schema: dict[str, Any], place: str = "") -> list[Input]:
    owner, definition = resolve(schema)
    required = definition.get("required", [])
    return [
        _input(owner, wire, place, field, wire in required)
        for wire, field in definition["properties"].items()
    ]


def inputs_of(endpoint: Endpoint) -> Iterator[Input]:
    parameters = endpoint.raw.get("parameters", [])
    outside = {p["name"] for p in parameters if p["in"] != "body"}
    for parameter in parameters:
        if parameter["in"] != "body":
            required = parameter.get("required", False)
            yield _input(endpoint.id, parameter["name"], parameter["in"], parameter, required)
            continue
        for field in fields_of(parameter["schema"], "body"):
            if field.wire in outside:
                field = Input(**(vars(field) | {"name": f"body_{field.name}"}))
            yield field


def open_inputs(operation: str) -> list[Input]:
    """The inputs that the table leaves to the caller."""
    row = TABLE[operation]
    decided = row.get("closed", {}).keys() | row.get("fixed", {}).keys()
    return [i for i in inputs_of(endpoint_of(operation)) if i.wire not in decided]


def is_paged(endpoint: Endpoint) -> bool:
    wires = {i.wire for i in inputs_of(endpoint)}
    return endpoint.method == "GET" and {"page", "limit"} <= wires


def empty_answer(endpoint: Endpoint) -> Any:
    """A successful answer of the declared shape with nothing in it."""
    code = min(code for code in endpoint.raw["responses"] if code.startswith("2"))
    response = endpoint.raw["responses"][code]
    if "$ref" in response:
        response = SPEC["responses"][response["$ref"].rsplit("/", 1)[1]]
    _, schema = resolve(response.get("schema", {}))
    if schema.get("type") == "array":
        return []
    fields = schema.get("properties", {}).items()
    return {name: [] for name, field in fields if field.get("type") == "array"}
