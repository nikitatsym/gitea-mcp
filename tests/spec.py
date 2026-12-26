"""Gitea's spec as the tests read it.

Nothing here comes from codegen/generate.py: a mistake there must not hide from its checks.
"""

from __future__ import annotations

import json
import keyword
import re
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import httpx2

CODEGEN = Path(__file__).resolve().parent.parent / "codegen"

SPEC: dict[str, Any] = json.loads((CODEGEN / "swagger.v1.json").read_text("utf-8"))
_ROWS: dict[str, Any] = tomllib.loads((CODEGEN / "operations.toml").read_text("utf-8"))
CLOSED: dict[str, str] = {name: row["closed"] for name, row in _ROWS.items() if isinstance(row.get("closed"), str)}
"""Why an endpoint has no operation, by the name that it would have."""
TABLE: dict[str, Any] = {name: row for name, row in _ROWS.items() if name not in CLOSED}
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
    max_bytes: int | None
    """The size over which a file is refused."""
    deprecated: bool
    empty: str
    """Why an empty value is refused, or "" if it is not."""
    every_key: str
    """Why a map without some of its keys is refused, or "" if it is not."""
    unless_public: dict[str, Any]
    needed_if: dict[str, Any]
    only_if: dict[str, Any]
    on_if: dict[str, Any]
    """The conditions for true and for a list with items; `only_if` is then about false and []."""
    not_with: frozenset[str]
    default: Any
    """What the server sends if the caller omits it, or None for nothing."""
    filled: str
    """The same in words, for a value that the server has to find out."""
    brief: str
    """When a text has to have a <brief>: "always", so that it is needed, "if given", or "" for never."""


class UnknownForm(Exception):
    """The spec says something that this module does not read; the message names the place."""


_TEXTS = {"title", "description", "x-go-name", "x-go-package"}
_SAYS = {
    "path": {"get", "put", "post", "delete", "patch"},
    "endpoint": {
        "tags", "summary", "description", "operationId", "consumes", "produces", "parameters",
        "responses", "deprecated",
    },
    "answer": {"description", "headers", "schema", "$ref"},
    "body": {"name", "in", "description", "required", "schema"},
    "reference": {"$ref"} | _TEXTS,
    "object": {"type", "properties", "required"} | _TEXTS,
    "value": _TEXTS | {
        "type", "format", "enum", "items", "additionalProperties", "minimum", "default", "example",
        "uniqueItems", "x-deprecated", "x-go-enum-desc",
    },
}
_SAYS["input"] = _SAYS["value"] | {"name", "in", "required", "collectionFormat"}


def _read(kind: str, node: Any, where: str) -> None:
    if not isinstance(node, dict) or not node.keys() <= _SAYS[kind]:
        odd = sorted(node.keys() - _SAYS[kind]) if isinstance(node, dict) else node
        raise UnknownForm(f"{where}: {odd} in the place of {kind}")


def _read_places(raw: dict[str, Any], where: str) -> None:
    """A file goes in a form of its own, and nothing else does."""
    places = {parameter["name"]: parameter["in"] for parameter in raw.get("parameters", [])}
    files = {p["name"] for p in raw.get("parameters", []) if p.get("type") == "file"}
    form = {name for name, place in places.items() if place == "formData"}
    if odd := set(places.values()) - {"path", "query", "body", "formData"}:
        raise UnknownForm(f"{where}: inputs in {sorted(odd)}")
    if files != form:
        raise UnknownForm(f"{where}: {sorted(files ^ form)} is a file outside a form, or no file in one")
    if form and ("body" in places.values() or "multipart/form-data" not in raw.get("consumes", [])):
        raise UnknownForm(f"{where}: a form that is not the whole body")


def _read_schemas(schemas: list[tuple[str, Any]]) -> None:
    """Read the named schemas and all that they hold."""
    while schemas:
        where, schema = schemas.pop()
        if not isinstance(schema, dict):
            raise UnknownForm(f"{where}: {schema} in the place of a schema")
        if "$ref" in schema:
            _read("reference", schema, where)
        elif "properties" in schema:
            _read("object", schema, where)
            for name in schema.get("required", []):
                if name not in schema["properties"]:
                    raise UnknownForm(f"{where}: requires {name}, which it does not have")
            schemas += [(f"{where}.{name}", field) for name, field in schema["properties"].items()]
        else:
            _read("value", schema, where)
            if schema.get("uniqueItems") and schema.get("type") != "string":
                raise UnknownForm(f"{where}: uniqueItems of {schema.get('type')}")
            inner = ("items", "additionalProperties")
            schemas += [(f"{where}.{key}", schema[key]) for key in inner if key in schema]


def endpoints(spec: dict[str, Any]) -> dict[str, Endpoint]:
    """The endpoints of `spec` by operationId; UnknownForm if the checks would miss a part of it."""
    found: dict[str, Endpoint] = {}
    schemas = list(spec["definitions"].items())
    answers = [(f"response {name}", answer) for name, answer in spec["responses"].items()]
    for path, methods in spec["paths"].items():
        _read("path", methods, path)
        for method, raw in methods.items():
            where = f"{method.upper()} {path}"
            _read("endpoint", raw, where)
            for parameter in raw.get("parameters", []):
                named = f"{where} {parameter.get('name')}"
                _read("body" if parameter.get("in") == "body" else "input", parameter, named)
                inline = {key: parameter[key] for key in parameter.keys() & _SAYS["value"]}
                schemas.append((named, parameter.get("schema", inline)))
            answers += [(f"{where} {code}", answer) for code, answer in raw["responses"].items()]
            _read_places(raw, where)
            endpoint = Endpoint(raw["operationId"], method.upper(), path, raw)
            if (same := found.setdefault(endpoint.id, endpoint)) is not endpoint:
                raise UnknownForm(f"{where}: {endpoint.id} is also {same.method} {same.path}")
    for where, answer in answers:
        _read("answer", answer, where)
        schemas += [(where, answer["schema"])] if "schema" in answer else []
    _read_schemas(schemas)
    return found


ENDPOINTS = endpoints(SPEC)


def endpoint_of(operation: str) -> Endpoint:
    """Also that of a closed one."""
    if named := _ROWS[operation].get("endpoint"):
        return ENDPOINTS[named]
    return next(e for e in ENDPOINTS.values() if e.id[0].upper() + e.id[1:] == operation)


def resolve(schema: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The name of the definition, if the schema refers to one, and the schema itself."""
    name = ""
    while "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[1]
        schema = SPEC["definitions"][name]
    return name, schema


# How a schema says that a value of each type is not empty.
_NOT_EMPTY: dict[str, dict[str, Any]] = {
    "string": {"minLength": 1},
    "integer": {"minimum": 1},
    "boolean": {"const": True},
    "array": {"minItems": 1},
    "object": {"minProperties": 1},
}


def _amended_type(schema: dict[str, Any], amended: dict[str, Any]) -> dict[str, Any]:
    if "type" in amended:
        schema = schema | {"type": amended["type"]}
    if "items" in amended:
        lists = [{"type": "array", "items": {"type": kind}} for kind in amended["items"]]
        schema = schema | {"anyOf": lists}
    if "enum" in amended:
        inner = next((key for key in ("items", "additionalProperties") if key in schema), None)
        values = {"enum": amended["enum"]}
        schema = schema | ({inner: schema[inner] | values} if inner else values)
    if "keys" in amended:
        schema = schema | {"propertyNames": {"enum": amended["keys"]}}
    if "every_key" in amended:
        schema = schema | {"required": amended["keys"]}
    return schema | _NOT_EMPTY[schema["type"]] if "empty" in amended else schema


def _input(
    wire: str, place: str, schema: dict[str, Any], required: bool, *changes: dict[str, Any]
) -> Input:
    """`changes` amend the inputs of the same owner by name, a later one over an earlier one."""
    amended = {k: v for by in changes for k, v in by.get(wire, {}).items()}
    name = amended.get("name", wire.replace("-", "_"))
    if keyword.iskeyword(name) or name in _THRIFT:
        name += "_"
    return Input(
        name=name,
        wire=wire,
        place=place,
        schema=_amended_type(schema, amended),
        required=amended.get("required", required) and "filled" not in amended,
        nullable=amended.get("nullable", False),
        encoding=amended.get("encoding"),
        max_bytes=amended.get("max_bytes"),
        deprecated=schema.get("x-deprecated", False),
        empty=amended.get("empty", ""),
        every_key=amended.get("every_key", ""),
        unless_public=amended.get("unless_public", {}),
        needed_if=amended.get("needed_if", {}),
        only_if=amended.get("only_if", {}),
        on_if=amended.get("on_if", {}),
        not_with=frozenset(amended.get("not_with", ())),
        default=amended.get("default"),
        filled=amended.get("filled", ""),
        brief=amended.get("brief", ""),
    )


def fields_of(schema: dict[str, Any], place: str = "", *changes: dict[str, Any]) -> list[Input]:
    """`changes` are the amendments beside those of the definition."""
    owner, definition = resolve(schema)
    required = definition.get("required", [])
    return [
        _input(wire, place, field, wire in required, AMENDMENTS.get(owner, {}), *changes)
        for wire, field in definition["properties"].items()
    ]


def has_text_body(endpoint: Endpoint) -> bool:
    return endpoint.raw.get("consumes") == ["text/plain"]


def _parameters(endpoint: Endpoint) -> list[dict[str, Any]]:
    """The declared parameters and those that the amendments add."""
    added = []
    for name, change in AMENDMENTS.get(endpoint.id, {}).items():
        if "schema" in change:
            added.append({"name": name, "in": "body", "schema": change["schema"]})
        if "query" in change:
            added.append({"name": name, "in": "query", "type": change["query"]})
    return endpoint.raw.get("parameters", []) + added


def has_body(endpoint: Endpoint) -> bool:
    return any(p["in"] == "body" for p in _parameters(endpoint))


def has_form(endpoint: Endpoint) -> bool:
    return any(p["in"] == "formData" for p in _parameters(endpoint))


def inputs_of(endpoint: Endpoint, own: dict[str, Any] | None = None) -> Iterator[Input]:
    """`own` are the amendments of one operation of the endpoint."""
    changes = AMENDMENTS.get(endpoint.id, {}), own or {}
    parameters = _parameters(endpoint)
    outside = {p["name"] for p in parameters if p["in"] != "body"}
    for parameter in parameters:
        if parameter["in"] != "body" or has_text_body(endpoint):
            required = parameter.get("required", False)
            schema = parameter.get("schema", parameter)
            yield _input(parameter["name"], parameter["in"], schema, required, *changes)
            continue
        for field in fields_of(parameter["schema"], "body", *changes):
            yield replace(field, name=f"body_{field.name}") if field.wire in outside else field


def open_inputs(operation: str) -> list[Input]:
    """The inputs that the table leaves to the caller."""
    row = TABLE[operation]
    decided = row.get("closed", {}).keys() | row.get("fixed", {}).keys()
    return [i for i in inputs_of(endpoint_of(operation), row.get("amend")) if i.wire not in decided]


def answer_schema(endpoint: Endpoint) -> dict[str, Any]:
    """The schema of the successful answer as the spec has it, or {} if there is none."""
    codes = [code for code in endpoint.raw["responses"] if code.startswith("2")]
    response = endpoint.raw["responses"][min(codes)] if codes else {}
    if "$ref" in response:
        response = SPEC["responses"][response["$ref"].rsplit("/", 1)[1]]
    return response.get("schema", {})


def _answer(endpoint: Endpoint) -> dict[str, Any]:
    return resolve(answer_schema(endpoint))[1]


def lists_of(operation: str) -> set[str]:
    """The definitions whose objects the answer lists, itself or in one of its fields."""
    answer = _answer(endpoint_of(operation))
    fields = [answer, *(resolve(field)[1] for field in answer.get("properties", {}).values())]
    return {resolve(field["items"])[0] for field in fields if field.get("type") == "array"}


def page_defaults(operation: str) -> dict[str, int]:
    """What the server sends to a list in pages for the page inputs that a caller omits."""
    row, endpoint = TABLE[operation], endpoint_of(operation)
    inputs = inputs_of(endpoint) if row.get("whole") else open_inputs(operation)
    wires = {i.wire for i in inputs}
    if endpoint.method != "GET" or "page" not in wires:
        return {}
    sizes = {"limit": 50, "per_page": 1000}
    return {"page": 1} | {w: row.get("page_size", cap) for w, cap in sizes.items() if w in wires}


def list_answer(operation: str, rows: Any, **others: Any) -> Any:
    """An answer of the declared shape with `rows` in the place of the list."""
    schema = _answer(endpoint_of(operation))
    if schema.get("type") == "array":
        return rows
    fields = schema.get("properties", {})
    lists = {name: rows for name, field in fields.items() if field.get("type") == "array"}
    return lists | {name: value for name, value in others.items() if name in fields}


def keeps_fields(operation: str) -> bool:
    """Whether the answer says more than its list, so that the caller gets all of it."""
    fields = _answer(endpoint_of(operation)).get("properties", {}).items()
    others = {name for name, field in fields if field.get("type") != "array"}
    return bool(others - {"ok", "total_count"})


def endpoints_of(operation: str) -> list[Endpoint]:
    """The endpoint of the operation, and the one that it reaches without the last input of the path."""
    also = TABLE[operation].get("also")
    return [endpoint_of(operation), *([ENDPOINTS[also]] if also else [])]


def _templates() -> Iterator[tuple[int, str, re.Pattern[str], Endpoint]]:
    """The paths of the endpoints, each with the number of its fixed characters: Gitea takes the most exact one."""
    for endpoint in ENDPOINTS.values():
        paths = [endpoint.path]
        if any(i.place == "path" and not (i.required or i.filled) for i in inputs_of(endpoint)):
            paths.append(endpoint.path.rpartition("/")[0])
        for path in paths:
            pattern = re.sub(r"\\{\w+\\}", "[^/]+", re.escape(path))
            yield len(re.sub(r"{\w+}", "", path)), endpoint.method, re.compile(pattern), endpoint


TEMPLATES = sorted(_templates(), key=lambda template: -template[0])


def undeclared(request: httpx2.Request) -> list[str]:
    """What the spec, with the amendments, does not know of a request to the API: Gitea would drop it silently."""
    path = request.url.raw_path.decode().partition("?")[0]
    where = f"{request.method} {path}"
    if not path.startswith("/api/v1/"):
        return []
    path = path.removeprefix("/api/v1")
    endpoint = next((e for _, m, p, e in TEMPLATES if m == request.method and p.fullmatch(path)), None)
    if endpoint is None:
        return [f"{where}: no such endpoint"]
    inputs = list(inputs_of(endpoint))
    query = {i.wire: i.required for i in inputs if i.place == "query"}
    problems = [f"{where}: no query input {name}" for name in request.url.params.keys() - query.keys()]
    needed = {name for name, required in query.items() if required}
    problems += [f"{where}: needs {name}" for name in needed - request.url.params.keys()]
    if has_form(endpoint) or has_text_body(endpoint):
        return problems
    if not has_body(endpoint):
        return problems + ([f"{where}: takes no body"] if request.content else [])
    body = [i for i in inputs if i.place == "body"]
    return problems + list(_odd_fields(where, json.loads(request.content or "{}"), body))


def _odd_fields(where: str, given: dict[str, Any], fields: list[Input]) -> Iterator[str]:
    yield from (f"{where}: no field {name}" for name in given.keys() - {field.wire for field in fields})
    yield from (f"{where}: needs {f.wire}" for f in fields if (f.required or f.filled) and f.wire not in given)
    for field in fields:
        target = resolve(field.schema)[1]
        schema = target["items"] if target.get("type") == "array" else field.schema
        if given.get(field.wire) and "properties" in resolve(schema)[1]:
            value = given[field.wire]
            for inner in value if isinstance(value, list) else [value]:
                yield from _odd_fields(f"{where} {field.wire}", inner, fields_of(schema))
