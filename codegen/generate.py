#!/usr/bin/env python3
"""Generate the operations from Gitea's spec; run it as `./dev.py generate`.

swagger.v1.json    what Gitea accepts, a copy of the test image's spec
amendments.toml    where the spec is wrong or silent
operations.toml    which operations exist, their groups, the closed inputs and endpoints

contract.json      what a caller sees: operations, groups, inputs and their types
binding.json       where the server sends each input

A form of the spec this script does not know stops it: guessing would hide an input.
"""

from __future__ import annotations

import copy
import json
import keyword
import re
import tomllib
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
GENERATED = HERE.parent / "src" / "gitea_mcp" / "generated"

GROUPS = frozenset(
    {
        "gitea_read",
        "gitea_write",
        "gitea_execute",
        "gitea_delete",
        "gitea_admin_read",
        "gitea_admin_write",
        "root",
    }
)

# Reserved by the grammar of Thrift: the contract will move there, and a name must survive it.
_THRIFT_WORDS = frozenset(
    {
        *("namespace", "include", "cpp_include", "cpp_type", "typedef", "service", "extends"),
        *("struct", "union", "exception", "enum", "const", "required", "optional", "throws"),
        *("void", "bool", "byte", "i8", "i16", "i32", "i64", "double", "string", "binary"),
        *("uuid", "map", "list", "set", "oneway", "async"),
        *("xsd_all", "xsd_optional", "xsd_nillable", "xsd_attrs"),
    }
)

_SCALARS: dict[tuple[Any, Any], str] = {
    ("string", None): "string",
    ("string", "email"): "string",
    ("string", "date-time"): "datetime",
    ("string", "date"): "date",
    ("integer", None): "int",
    ("integer", "int64"): "int",
    ("boolean", None): "bool",
}

_USED = {"type", "format", "enum", "items", "collectionFormat", "minimum", "default", "description"}
_USED |= {"additionalProperties", "x-deprecated"}
# These come from the amendments.
_RULES = ("needed_if", "only_if", "on_if", "not_with")
_AMENDED = {"x-nullable", "x-encoding", "x-items", "x-keys", "x-empty", "x-name", "x-every_key"}
_AMENDED |= {"x-unless_public", "x-max_bytes", "x-default", "x-filled", "x-brief"} | {f"x-{key}" for key in _RULES}
# Says nothing about the value. Of uniqueItems this is so for a string only, see _check_schema.
_IGNORED = {"name", "in", "required", "x-go-name", "x-go-package", "x-go-enum-desc", "example"}
_IGNORED |= {"uniqueItems"}

# What the spec may say of the other things in it.
_METHODS = {"get", "post", "put", "patch", "delete"}
_OPERATION = {"operationId", "summary", "description", "tags", "deprecated", "consumes", "produces"}
_OPERATION |= {"parameters", "responses"}
_RESPONSE = {"$ref", "description", "schema", "headers"}
_ABOUT = {"title", "description", "x-go-name", "x-go-package"}
_REFERENCE = {"$ref"} | _ABOUT
_OBJECT = {"type", "properties", "required"} | _ABOUT

_ROW_KEYS = {"group", "endpoint", "renamed", "doc", "closed", "fixed", "extra", "response"}
_ROW_KEYS |= {"page_size", "end", "redirects", "whole", "amend", "also", "max_bytes", "too_large"}
_AMENDMENT_KEYS = {"name", "type", "required", "nullable", "encoding", "items", "schema", "query"}
_AMENDMENT_KEYS |= {"enum", "keys", "every_key", "empty", "max_bytes", "unless_public", *_RULES}
_AMENDMENT_KEYS |= {"default", "filled", "brief", "doc", "reason"}

# By the content types an endpoint declares; "either" leaves it to the answer's Content-Type.
_RESPONSES = {
    ("application/json",): "json",
    ("text/plain",): "text",
    ("text/html",): "text",
    ("application/json", "text/plain"): "either",
}
_DATE_DOCS = {
    "datetime": "RFC 3339 with an offset, such as 2026-01-31T00:00:00Z",
    "date": "A day, such as 2026-01-31",
}

_ENDS = {"total", "counter", "link", "truncated", "unknown"}
_NEXT = "where `next` is the params of the next page"
_PAGE_DOCS = {
    "all": f"Page number, from 1: answers {{items, next}}, {_NEXT}, absent after the last. Omit for the whole list.",
    "one": f"Page number, from 1. Answers {{items, next}}, {_NEXT}, absent after the last.",
    "fields": "Page number, from 1. The answer has `next`, the params of the next page, until the last.",
    "unknown": f"Page number, from 1: answers {{items, next}}, {_NEXT}. It is always there, because Gitea does not tell the end. Omit for the list as far as the server finds it.",
}
# The names that Gitea has for a page size, and the caps it has by default.
_PAGE_SIZES = {"limit": 50, "per_page": 1000}


class Refused(Exception):
    """The input files and the spec do not fit; the message names the place."""


def public_name(wire: str) -> str:
    """Gitea's name, changed only where Python or Thrift does not allow it."""
    name = re.sub(r"\W", "_", wire)
    return f"{name}_" if keyword.iskeyword(name) or name in _THRIFT_WORDS else name


def operation_name(operation_id: str) -> str:
    return operation_id[0].upper() + operation_id[1:]


def _text(raw: str) -> str:
    return " ".join(raw.split())


def _known(node: Any, keys: set[str], where: str) -> None:
    if not isinstance(node, dict):
        raise Refused(f"{where}: {node!r} is not an object")
    if unknown := node.keys() - keys:
        raise Refused(f"{where}: unknown keys {sorted(unknown)}")


def _check_schema(schema: Any, where: str) -> None:
    kind = _USED | _IGNORED | _ABOUT
    if isinstance(schema, dict) and schema.keys() & {"$ref", "properties"}:
        kind = _REFERENCE if "$ref" in schema else _OBJECT
    _known(schema, kind, where)
    if schema.get("uniqueItems") and schema.get("type") != "string":
        raise Refused(f"{where}: unknown meaning of uniqueItems for the type {schema.get('type')!r}")
    fields = schema.get("properties", {})
    if lost := sorted(set(schema.get("required", ())) - fields.keys()):
        raise Refused(f"{where}: `required` names {lost}, which are not among the fields")
    for name, field in fields.items():
        _check_schema(field, f"{where}.{name}")
    for key, mark in (("items", "[]"), ("additionalProperties", "{}")):
        if key in schema:
            _check_schema(schema[key], f"{where}{mark}")


def _check_response(response: Any, where: str) -> None:
    _known(response, _RESPONSE, where)
    if "schema" in response:
        _check_schema(response["schema"], where)


def check(spec: dict[str, Any]) -> None:
    """Refuse a spec with something that the rest of this script would not notice."""
    places: dict[str, str] = {}
    for path, item in spec["paths"].items():
        _known(item, _METHODS, path)
        for method, operation in item.items():
            where = f"{method.upper()} {path}"
            _known(operation, _OPERATION, where)
            if not (id_ := operation.get("operationId")):
                raise Refused(f"{where}: no operationId")
            other = places.setdefault(operation_name(id_), where)
            if other != where:
                raise Refused(f"{where}: the operationId {id_} is taken by {other}")
            for parameter in operation.get("parameters", []):
                place = f"{where}: {parameter.get('name')}"
                _known(parameter, _USED | _IGNORED | {"schema"}, place)
                inline = {key: value for key, value in parameter.items() if key != "required"}
                _check_schema(parameter.get("schema", inline), place)
            for code, response in operation["responses"].items():
                _check_response(response, f"{where}: {code}")
    for name, definition in spec["definitions"].items():
        _check_schema(definition, name)
    for name, response in spec["responses"].items():
        _check_response(response, f"response {name}")


def endpoints(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        operation["operationId"]: operation | {"method": method.upper(), "path": path}
        for path, item in spec["paths"].items()
        for method, operation in item.items()
    }


def amend(spec: dict[str, Any], amendments: dict[str, Any]) -> None:
    """Apply the amendments to `spec`; one that changes nothing is out of date."""
    operations = {op["operationId"]: op for item in spec["paths"].values() for op in item.values()}
    # An operation amends its own copy of a definition, so the definitions come first.
    for target, fields in sorted(amendments.items(), key=lambda item: item[0] in operations):
        for wire, change in fields.items():
            where = f"amendment {target}.{wire}"
            if unknown := change.keys() - _AMENDMENT_KEYS:
                raise Refused(f"{where}: unknown keys {sorted(unknown)}")
            if change.keys() - {"doc", "reason"} and not change.get("reason"):
                raise Refused(f"{where}: no reason")
            if "schema" in change:
                _check_schema(change["schema"], where)
                _declare(operations.get(target), "body", {"name": wire, "schema": change["schema"]}, where)
                continue
            if "query" in change:
                _declare(operations.get(target), "query", {"name": wire, "type": change["query"]}, where)
                continue
            if target in spec["definitions"]:
                owner = spec["definitions"][target]
                schema = owner["properties"].get(wire)
                required = wire in owner.get("required", [])
            elif target in operations:
                parameters = operations[target].get("parameters", [])
                named = (p for p in parameters if p["name"] == wire and p["in"] != "body")
                owner = schema = next(named, None)
                required = bool(schema and schema.get("required"))
                if schema is None and (body := _own_body(spec, parameters)):
                    owner, schema = body, body["properties"].get(wire)
                    required = wire in body.get("required", [])
            else:
                raise Refused(f"{where}: the spec has no such operation or definition")
            if schema is None:
                raise Refused(f"{where}: the spec has no such input")
            for key, value in change.items():
                if key == "reason":
                    continue
                if key == "required":
                    if value == required:
                        raise Refused(f"{where}: `required` changes nothing")
                    if owner is schema:
                        schema["required"] = value
                    else:
                        names = set(owner.get("required", []))
                        owner["required"] = sorted(names | {wire} if value else names - {wire})
                    continue
                if key == "enum":
                    values = schema.get("items", schema.get("additionalProperties", schema))
                    if "enum" in values:
                        raise Refused(f"{where}: the spec lists the values itself")
                    values["enum"] = value
                    continue
                if key == "name" and (value == public_name(wire) or value != public_name(value)):
                    raise Refused(f"{where}: `name` changes nothing or is not a name")
                if key == "default" and schema.get("default") == value:
                    raise Refused(f"{where}: `default` changes nothing")
                key = {"doc": "description", "type": "type"}.get(key, f"x-{key}")
                if schema.get(key) == value:
                    raise Refused(f"{where}: `{key}` changes nothing")
                schema[key] = value


def _own_body(spec: dict[str, Any], parameters: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The definition of an operation's body, as a copy that no other operation shares."""
    body = next((p for p in parameters if p["in"] == "body"), None)
    if body is None:
        return None
    if "$ref" in body["schema"]:
        definition = spec["definitions"][body["schema"]["$ref"].rsplit("/", 1)[1]]
        body["schema"] = copy.deepcopy(definition)
    return body["schema"] if "properties" in body["schema"] else None


def _declare(operation: dict[str, Any] | None, place: str, input_: dict[str, Any], where: str) -> None:
    """Give an operation an input that its handler reads and the spec does not mention."""
    if operation is None:
        raise Refused(f"{where}: the spec has no such operation")
    parameters = operation.setdefault("parameters", [])
    same = [p for p in parameters if p["in"] == place]
    if any(place == "body" or p["name"] == input_["name"] for p in same):
        raise Refused(f"{where}: the spec declares it already")
    parameters.append(input_ | {"in": place})


class Generator:
    def __init__(self, spec: dict[str, Any], amendments: dict[str, Any]) -> None:
        """It changes `spec`."""
        check(spec)
        amend(spec, amendments)
        self._definitions = spec["definitions"]
        self._responses = spec["responses"]
        self._endpoints = endpoints(spec)
        self._names = {operation_name(id_): id_ for id_ in self._endpoints}
        self._models: dict[str, Any] = {}
        self._model_bindings: dict[str, Any] = {}

    def run(self, table: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        closed = {self._closed(name, row) for name, row in table.items() if _is_closed(row)}
        table = {name: row for name, row in table.items() if not _is_closed(row)}
        contract: dict[str, Any] = {}
        binding: dict[str, Any] = {}
        spelled: dict[str, str] = {}
        for name, row in sorted(table.items()):
            if (other := spelled.setdefault(name.lower(), name)) != name:
                raise Refused(f"{name}: its name differs from that of {other} by case only")
            contract[name], binding[name] = self.operation(name, row)
        used = {self._endpoint_of(name, row) for name, row in table.items()}
        renamed = {self._endpoint_of(name, row) for name, row in table.items() if row.get("renamed")}
        for id_ in sorted(used):
            if operation_name(id_) not in table and id_ not in renamed:
                raise Refused(f"{id_}: none of its operations is named {operation_name(id_)}")
            if operation_name(id_) in table and id_ in renamed:
                raise Refused(f"{id_}: `renamed`, but {operation_name(id_)} is in the table too")
        served = used | {row["also"] for row in table.values() if "also" in row}
        if both := sorted(served & closed):
            raise Refused(f"{both} are closed, but an operation serves them")
        if lost := sorted(self._endpoints.keys() - served - closed):
            raise Refused(f"no operation serves {lost}")
        return (
            {"models": dict(sorted(self._models.items())), "operations": contract},
            {"models": dict(sorted(self._model_bindings.items())), "operations": binding},
        )

    def _closed(self, name: str, row: dict[str, Any]) -> str:
        """The endpoint that the row closes."""
        if row.keys() != {"closed"} or not row["closed"].strip():
            raise Refused(f"{name}: a closed endpoint has a reason and nothing else")
        return self._endpoint_of(name, row)

    def _endpoint_of(self, name: str, row: dict[str, Any]) -> str:
        id_ = row.get("endpoint") or self._names.get(name)
        if id_ not in self._endpoints:
            raise Refused(f"{name}: the spec has no operation {id_ or name}")
        return str(id_)

    def operation(self, name: str, row: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        if unknown := row.keys() - _ROW_KEYS:
            raise Refused(f"{name}: unknown keys {sorted(unknown)}")
        if row.get("group") not in GROUPS:
            raise Refused(f"{name}: unknown group {row.get('group')!r}")
        endpoint = self._endpoints[self._endpoint_of(name, row)]
        if "amend" in row:
            endpoint = self._amended(endpoint, row["amend"])
        if "also" in row:
            self._check_also(name, endpoint, row["also"])
        inputs, body = self._inputs(name, endpoint)
        closed, fixed = dict(row.get("closed", {})), dict(row.get("fixed", {}))
        offered = {i["wire"] for i in inputs} - closed.keys() - fixed.keys()
        paging = self._paging(name, endpoint, offered, row)
        page_docs, sizes = self._page_inputs(name, paging, offered, row)

        fields: list[dict[str, Any]] = []
        wires: list[dict[str, Any]] = []
        refused: list[dict[str, str]] = []
        for entry in inputs:
            wire, place = entry["wire"], entry["in"]
            field = entry["field"]
            if why := closed.pop(wire, None):
                if field.get("required"):
                    raise Refused(f"{name}.{wire}: a required input cannot be closed")
                refused.append({"name": field["name"], "why": why})
                continue
            if entry["deprecated"]:
                raise Refused(f"{name}.{wire}: the spec deprecates it; close it, naming what to use")
            target = {"in": place, "wire": wire}
            if wire in fixed:
                wires.append(target | {"fixed": json.loads(fixed.pop(wire))})
                continue
            if wire in page_docs:
                field["doc"] = page_docs[wire]
                if wire in sizes:
                    field["default"] = sizes[wire]
            fields.append(field)
            wires.append({"name": field["name"]} | target | entry["how"])
        if left := closed.keys() | fixed.keys():
            raise Refused(f"{name}: no such inputs to close or fix: {sorted(left)}")
        _link_rules(name, fields, {t["wire"]: t["name"] for t in wires if "name" in t})
        fields += [{"name": extra} | how for extra, how in row.get("extra", {}).items()]
        fields.sort(key=lambda field: not field.get("required"))
        _check_names(name, fields)

        doc = row.get("doc") or "\n\n".join(
            _text(endpoint[key]) for key in ("summary", "description") if endpoint.get(key)
        )
        if not doc:
            raise Refused(f"{name}: no description")
        binding: dict[str, Any] = {"method": endpoint["method"], "path": endpoint["path"]}
        binding["response"] = self._response(name, endpoint, row.get("response"))
        if body:
            binding["body"] = body
        binding |= paging
        if row.get("redirects"):
            binding["redirects"] = True
        limit: dict[str, Any] = {key: row[key] for key in ("max_bytes", "too_large") if key in row}
        if limit and (len(limit) != 2 or binding["response"] != "bytes"):
            raise Refused(f"{name}: `max_bytes` and `too_large` go together, with `response` = \"bytes\"")
        binding |= limit
        binding["inputs"] = wires
        contract = {"group": row["group"], "doc": doc, "inputs": fields}
        return contract | ({"closed": refused} if refused else {}), binding

    def _amended(self, endpoint: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
        """A copy with the amendments of one operation, which the others of the endpoint do not get."""
        own = copy.deepcopy(endpoint)
        amend(
            {"paths": {own["path"]: {"": own}}, "definitions": self._definitions},
            {own["operationId"]: changes},
        )
        return own

    def _check_also(self, name: str, endpoint: dict[str, Any], other: str) -> None:
        """The other endpoint has to be this one without the last segment of its path."""
        path, _, last = endpoint["path"].rpartition("/")
        short = self._endpoints.get(other, {})
        if (short.get("method"), short.get("path")) != (endpoint["method"], path):
            raise Refused(f"{name}: `also` names {other}, which is not {endpoint['method']} {path}")
        rest = [p for p in endpoint["parameters"] if f"{{{p['name']}}}" != last]
        if any(p.get("required") for p in endpoint["parameters"] if p not in rest):
            raise Refused(f"{name}: `also`, but the last segment of the path is required")
        if {(p["name"], p["in"]) for p in rest} != {(p["name"], p["in"]) for p in short.get("parameters", [])}:
            raise Refused(f"{name}: `also` names {other}, which has other inputs")

    def _inputs(
        self, name: str, endpoint: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], str | None]:
        """The inputs of the endpoint, and how its body is sent, if it has one."""
        entries: list[dict[str, Any]] = []
        body: dict[str, Any] | None = None
        for parameter in endpoint.get("parameters", []):
            wire, place = parameter["name"], parameter["in"]
            where = f"{name}.{wire}"
            if place == "body":
                body = parameter
                continue
            if place not in ("path", "query", "formData"):
                raise Refused(f"{where}: unknown place {place!r}")
            many = parameter.get("type") == "array"
            if many and (place, parameter.get("collectionFormat")) != ("query", "multi"):
                raise Refused(f"{where}: unknown way to send a list")
            if parameter.get("x-nullable"):
                raise Refused(f"{where}: a {place} input cannot carry null")
            required = bool(parameter.get("required"))
            can_miss = not required and "x-filled" not in parameter
            if place == "path" and can_miss and not endpoint["path"].endswith(f"/{{{wire}}}"):
                raise Refused(f"{where}: only the last segment of a path can be omitted")
            field, how = self._field(parameter, required, where, wire)
            if place == "path" and wire in ("owner", "repo"):
                field.pop("doc", None)  # repeats the name
            if place == "formData":
                if field["type"] != "file" or not required:
                    raise Refused(f"{where}: a form is sent only with a file, which has to be required")
                place = "form"
            entries.append(_entry(wire, place, parameter, field, how))
        consumes = endpoint.get("consumes", ["application/json"])
        if any(entry["in"] == "form" for entry in entries):
            if body is not None or "multipart/form-data" not in consumes:
                raise Refused(f"{name}: a form beside another body, or as one of {consumes}")
            return entries, "form"
        if body is None:
            return entries, None
        if consumes == ["text/plain"] and body["schema"] == {"type": "string"}:
            wire = body["name"]
            schema = {"type": "string", "description": body.get("description", "")}
            field, how = self._field(schema, bool(body.get("required")), f"{name}.{wire}", wire)
            entries.append(_entry(wire, "body", schema, field, how))
            return entries, "text"
        if consumes != ["application/json"]:
            raise Refused(f"{name}: unknown body type {consumes}")
        definition = self._resolve(body["schema"])
        if "properties" not in definition:
            raise Refused(f"{name}: the body is not an object with known fields")
        taken = {entry["field"]["name"] for entry in entries}
        for wire, schema in definition["properties"].items():
            required = wire in definition.get("required", [])
            field, how = self._field(schema, required, f"{name}.{wire}", wire)
            if field["name"] in taken:
                field["name"] = f"body_{field['name']}"
            entries.append(_entry(wire, "body", schema, field, how))
        return entries, "json"

    def _resolve(self, schema: dict[str, Any]) -> dict[str, Any]:
        while "$ref" in schema:
            schema = self._definitions[schema["$ref"].rsplit("/", 1)[1]]
        return schema

    def _field(
        self, schema: dict[str, Any], required: bool, where: str, wire: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        name = schema.get("x-name") or public_name(wire)
        is_file = schema.get("type") == "file"
        field: dict[str, Any] = {"name": name, "type": "file" if is_file else self._type(schema, where)}
        filled = schema.get("x-filled")
        if required and not filled:
            field["required"] = True
        if schema.get("x-nullable"):
            field["nullable"] = True
        if "minimum" in schema:
            field["min"] = schema["minimum"]
        doc = [_text(schema.get("description", ""))]
        if "x-default" in schema:
            field["default"] = schema["x-default"]
            if required or filled or field["default"] not in _values(field["type"]):
                raise Refused(f"{where}: `default` does not fit the input")
        elif "default" in schema:
            doc.append(f"Default: {json.dumps(schema['default'])}")
        if filled:
            doc.append(f"Default: {filled}")
        if keys := schema.get("x-keys"):
            doc.append(f"The keys are {', '.join(keys)}")
        if advice := schema.get("x-every_key"):
            if not keys:
                raise Refused(f"{where}: `every_key` without `keys`")
            field["every_key"] = advice
            doc.append(f"All of them are needed: {advice}")
        if advice := schema.get("x-empty"):
            field["empty"] = advice
            empty = {"integer": "0", "boolean": "false"}.get(schema["type"], "empty")
            doc.append(f"Not {empty}: {advice}")
        if max_bytes := schema.get("x-max_bytes"):
            field["max_bytes"] = max_bytes
            doc.append(f"At most {max_bytes} bytes")
        if limit := schema.get("x-unless_public"):
            if limit.keys() - {"is", "required"} or limit.get("is") not in _values(field["type"]):
                raise Refused(f"{where}: `unless_public` does not fit the input")
            field["unless_public"] = limit
        if brief := schema.get("x-brief"):
            if brief not in ("always", "if given") or field["type"] != "string" or "description" not in schema:
                raise Refused(f"{where}: `brief` does not fit the input")
            field["brief"] = brief
        field |= {key: schema[f"x-{key}"] for key in _RULES if f"x-{key}" in schema}
        if isinstance(field["type"], str):
            doc.append(_DATE_DOCS.get(field["type"], ""))
        if text := ". ".join(part.removesuffix(".") for part in doc if part):
            field["doc"] = f"{text}."
        how = {}
        if encoding := schema.get("x-encoding"):
            if encoding != "base64" or field["type"] not in ("string", "file"):
                raise Refused(f"{where}: unknown encoding {encoding!r} of {field['type']}")
            how["encoding"] = encoding
        if is_file and not encoding and schema.get("in") != "formData":
            raise Refused(f"{where}: a file is sent in a form, or in JSON as base64")
        if bool(max_bytes) != bool(is_file and encoding):
            raise Refused(f"{where}: `max_bytes` is for a file in base64, which is read whole, and it needs one")
        return field, how

    def _type(self, schema: dict[str, Any], where: str) -> Any:
        if "$ref" in schema:
            name = schema["$ref"].rsplit("/", 1)[1]
            definition = self._definitions[name]
            if "properties" not in definition:
                return self._type(definition, where)
            self._model(name, definition)
            return {"model": name}
        if unknown := schema.keys() - _USED - _AMENDED - _IGNORED:
            raise Refused(f"{where}: unknown keys {sorted(unknown)}")
        kind, form = schema.get("type"), schema.get("format")
        if "x-items" in schema:
            if kind != "array" or not isinstance(self._type(schema["items"] or {"type": "string"}, where), str):
                raise Refused(f"{where}: an amendment types the items of what is not a list of plain values")
            return {"any": [{"list": self._type({"type": item}, where)} for item in schema["x-items"]]}
        if kind == "array":
            return {"list": self._type(schema["items"], where)}
        if kind == "object" and "additionalProperties" in schema:
            keys = {"enum": schema["x-keys"]} if "x-keys" in schema else "string"
            return {"map": [keys, self._type(schema["additionalProperties"], where)]}
        if (kind, form) not in _SCALARS:
            raise Refused(f"{where}: unknown type {kind!r}, format {form!r}")
        scalar = _SCALARS[kind, form]
        if "enum" in schema:
            if scalar != "string":
                raise Refused(f"{where}: unknown enum of {scalar}")
            return {"enum": schema["enum"]}
        return scalar

    def _model(self, name: str, definition: dict[str, Any]) -> None:
        if name in self._models:
            return
        self._models[name] = fields = []
        self._model_bindings[name] = wires = []
        for wire, schema in definition["properties"].items():
            required = wire in definition.get("required", [])
            if schema.get("x-deprecated"):
                raise Refused(f"{name}.{wire}: the spec deprecates a field, which cannot be closed")
            if schema.keys() & {"x-default", "x-filled"}:
                raise Refused(f"{name}.{wire}: `default` and `filled` do not work inside an object")
            field, how = self._field(schema, required, f"{name}.{wire}", wire)
            fields.append(field)
            wires.append({"name": field["name"], "wire": wire} | how)
        _check_names(name, fields)
        _link_rules(name, fields, {target["wire"]: target["name"] for target in wires})

    def _success(self, endpoint: dict[str, Any]) -> dict[str, Any]:
        """The schema of the successful answer, or {} if there is none."""
        code = min(code for code in endpoint["responses"] if code.startswith("2"))
        response = endpoint["responses"][code]
        if "$ref" in response:
            response = self._responses[response["$ref"].rsplit("/", 1)[1]]
        return self._resolve(response.get("schema", {}))

    def _paging(
        self, name: str, endpoint: dict[str, Any], offered: set[str], row: dict[str, Any]
    ) -> dict[str, Any]:
        """The keys of the binding that say how a list in pages is read; none for another answer."""
        whole = row.get("whole", False)
        if whole and "page" not in row.get("closed", {}):
            raise Refused(f"{name}: `whole`, but `page` is not closed")
        if endpoint["method"] != "GET" or not (whole or "page" in offered):
            if row.keys() & {"end", "page_size"}:
                raise Refused(f"{name}: `end` or `page_size`, but the endpoint does not serve pages")
            return {}
        paging: dict[str, Any] = {"pages": "one" if "page_size" in row else "all"}
        answer = self._success(endpoint)
        if answer.get("type") != "array":
            fields = answer.get("properties", {})
            lists = [field for field, schema in fields.items() if schema.get("type") == "array"]
            if len(lists) != 1:
                raise Refused(f"{name}: cannot tell which field of a page holds the items: {lists}")
            paging["items"] = lists[0]
            # An answer that says more than its list keeps its fields, so its pages stay apart.
            if fields.keys() - {lists[0], "ok", "total_count"}:
                paging |= {"pages": "all" if whole else "one", "fields": True}
        if (end := row.get("end", "total")) not in _ENDS:
            raise Refused(f"{name}: unknown `end` {end!r}")
        return paging | ({"end": end} if "end" in row else {})

    def _page_inputs(
        self, name: str, paging: dict[str, Any], offered: set[str], row: dict[str, Any]
    ) -> tuple[dict[str, str], dict[str, int]]:
        """The descriptions and the defaults of the inputs that choose a page."""
        if not paging:
            return {}, {}
        pages = paging["pages"]
        kind = "unknown" if row.get("end") == "unknown" else "fields" if "fields" in paging else pages
        docs, defaults = {"page": _PAGE_DOCS[kind]}, {"page": 1} if pages == "one" else {}
        sizes = _PAGE_SIZES.keys() & offered
        if "page_size" in row and not sizes:
            raise Refused(f"{name}: `page_size`, but the endpoint takes none")
        for wire in sizes:
            when = ", with `page` only" if pages == "all" else ""
            docs[wire] = f"Items per page{when}; Gitea caps it, by default at {_PAGE_SIZES[wire]}."
            defaults[wire] = row.get("page_size", _PAGE_SIZES[wire])
        return docs, defaults

    def _response(self, name: str, endpoint: dict[str, Any], decided: str | None) -> str:
        produces = endpoint.get("produces", ["application/json"])
        by_spec = _RESPONSES.get(tuple(sorted(produces)))
        if decided not in (None, "json", "file", "bytes") or decided == by_spec is not None:
            raise Refused(f"{name}: `response` is unknown or repeats the spec")
        if (response := decided or by_spec) is None:
            raise Refused(f"{name}: unknown response type {produces}; decide it in the table")
        is_list = response == "json" and self._success(endpoint).get("type") == "array"
        return "list" if is_list else response


def _is_closed(row: dict[str, Any]) -> bool:
    """Whether the row closes its endpoint; that of an operation has a table of closed inputs there."""
    return isinstance(row.get("closed"), str)


def _check_names(where: str, fields: list[dict[str, Any]]) -> None:
    names = [field["name"] for field in fields]
    if twice := sorted({name for name in names if names.count(name) > 1}):
        raise Refused(f"{where}: two inputs would be named {twice}")


def _values(kind: Any) -> list[Any]:
    """The values of a type that has few of them, [] for another one."""
    if kind == "bool":
        return [True, False]
    return kind["enum"] if isinstance(kind, dict) and "enum" in kind else []


def _link_rules(where: str, fields: list[dict[str, Any]], names: dict[str, str]) -> None:
    """Make the rules of the inputs name other inputs as a caller does, and tell them in `doc`."""
    types = {field["name"]: field["type"] for field in fields}
    for field in fields:
        for rule in _RULES:
            if unknown := [wire for wire in field.get(rule, ()) if wire not in names]:
                raise Refused(f"{where}.{field['name']}: `{rule}` names {unknown}, which are not offered")
        needed, only, on = (_conditions(where, field, rule, names, types) for rule in _RULES[:3])
        rules = [f"Needed if {needed}{', refused otherwise' if needed == only else ''}."] if needed else []
        if only and only != needed:
            rules.append(f"Taken only if {only}.")
        if on:
            is_list = isinstance(field["type"], dict) and "list" in field["type"]
            if field["type"] != "bool" and not is_list:
                raise Refused(f"{where}.{field['name']}: `on_if` is for a boolean or a list")
            rules.append(f"{'A list with items' if is_list else 'true'} is taken only if {on}.")
        if "not_with" in field:
            field["not_with"] = [names[wire] for wire in field["not_with"]]
            rules.append(f"Not together with {' or '.join(field['not_with'])}.")
        if rules:
            field["doc"] = " ".join([*filter(None, [field.get("doc")]), *rules])


def _conditions(
    where: str, field: dict[str, Any], rule: str, names: dict[str, str], types: dict[str, Any]
) -> str:
    """The text of a rule with conditions, "" if the input has none."""
    texts = []
    for wire, values in field.get(rule, {}).items():
        name, kind = names[wire], types[names[wire]]
        if values == "given":
            texts.append(f"{name} is given")
            continue
        if not values or any(value not in _values(kind) for value in values):
            raise Refused(f"{where}.{field['name']}: {name} does not take the values of `{rule}`")
        *others, last = [json.dumps(value) if kind == "bool" else value for value in values]
        texts.append(f"{name} is {', '.join(others)}{' or ' if others else ''}{last}")
    if rule in field:
        field[rule] = {names[wire]: values for wire, values in field[rule].items()}
    return " and ".join(texts)


def _entry(
    wire: str, place: str, schema: dict[str, Any], field: dict[str, Any], how: dict[str, Any]
) -> dict[str, Any]:
    deprecated = bool(schema.get("x-deprecated"))
    return {"wire": wire, "in": place, "field": field, "how": how, "deprecated": deprecated}


def render(node: Any, indent: str = "") -> str:
    """JSON with one input per line, so that a diff shows a new input before agents get it."""
    is_input = isinstance(node, dict) and ("name" in node or "in" in node)
    if not node or is_input or not isinstance(node, dict | list):
        return json.dumps(node)
    inner = f"{indent} "
    if isinstance(node, dict):
        lines = [f"{json.dumps(key)}: {render(value, inner)}" for key, value in node.items()]
    else:
        lines = [render(value, inner) for value in node]
    start, end = "{}" if isinstance(node, dict) else "[]"
    return f"{start}\n" + ",\n".join(f"{inner}{line}" for line in lines) + f"\n{indent}{end}"


def generate() -> dict[Path, str]:
    """The generated files and their text."""
    spec = json.loads((HERE / "swagger.v1.json").read_text("utf-8"))
    amendments, table = (
        tomllib.loads((HERE / name).read_text("utf-8")) for name in ("amendments.toml", "operations.toml")
    )
    contract, binding = Generator(spec, amendments).run(table)
    return {
        GENERATED / "contract.json": f"{render(contract)}\n",
        GENERATED / "binding.json": f"{render(binding)}\n",
    }


if __name__ == "__main__":
    for path, text in generate().items():
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, "utf-8")
        print(f"wrote {path.relative_to(HERE.parent)}")
