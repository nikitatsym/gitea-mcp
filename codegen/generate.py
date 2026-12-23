#!/usr/bin/env python3
"""Generate the operations from Gitea's spec; run it as `./dev.py generate`.

swagger.v1.json    what Gitea accepts, a copy of the test image's spec
amendments.toml    where the spec is wrong or silent
operations.toml    which operations exist, their groups and closed inputs

contract.json      what a caller sees: operations, groups, inputs and their types
binding.json       where the server sends each input

A form of the spec this script does not know stops it: guessing would hide an input.
"""

from __future__ import annotations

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
    ("integer", None): "int",
    ("integer", "int64"): "int",
    ("boolean", None): "bool",
}

# `x-nullable` and `x-encoding` come from the amendments.
_USED = {"type", "format", "enum", "items", "collectionFormat", "minimum", "default", "description"}
_USED |= {"x-nullable", "x-encoding"}
# Says nothing about the value; uniqueItems stands only on strings, where it means nothing.
_IGNORED = {"name", "in", "required", "x-go-name", "x-go-enum-desc", "example", "uniqueItems"}

_ROW_KEYS = {"group", "endpoint", "doc", "closed", "fixed", "extra", "response", "page_size"}
_AMENDMENT_KEYS = {"required", "nullable", "encoding", "doc", "reason"}

_PAGE_DOCS = {"page": "Page number, from 1. Omit it to get all pages.", "limit": "Page size."}
_ONE_PAGE_DOCS = {
    "page": "Page number, from 1. To get the rest, ask for the next pages until one is empty.",
    "limit": "Page size; Gitea caps it, by default at 50.",
}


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


def endpoints(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        operation["operationId"]: operation | {"method": method.upper(), "path": path}
        for path, item in spec["paths"].items()
        for method, operation in item.items()
    }


def amend(spec: dict[str, Any], amendments: dict[str, Any]) -> None:
    """Apply the amendments to `spec`; one that changes nothing is out of date."""
    operations = endpoints(spec)
    for target, fields in amendments.items():
        for wire, change in fields.items():
            where = f"amendment {target}.{wire}"
            if unknown := change.keys() - _AMENDMENT_KEYS:
                raise Refused(f"{where}: unknown keys {sorted(unknown)}")
            if change.keys() - {"doc", "reason"} and not change.get("reason"):
                raise Refused(f"{where}: no reason")
            if target in spec["definitions"]:
                owner = spec["definitions"][target]
                schema = owner["properties"].get(wire)
                required = wire in owner.get("required", [])
            elif target in operations:
                parameters = operations[target].get("parameters", [])
                named = (p for p in parameters if p["name"] == wire and p["in"] != "body")
                owner = schema = next(named, None)
                required = bool(schema and schema.get("required"))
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
                key = {"doc": "description"}.get(key, f"x-{key}")
                if schema.get(key) == value:
                    raise Refused(f"{where}: `{key}` changes nothing")
                schema[key] = value


class Generator:
    def __init__(self, spec: dict[str, Any]) -> None:
        self._definitions = spec["definitions"]
        self._responses = spec["responses"]
        self._endpoints = endpoints(spec)
        self._names = {operation_name(id_): id_ for id_ in self._endpoints}
        self._models: dict[str, Any] = {}
        self._model_bindings: dict[str, Any] = {}

    def run(self, table: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        contract: dict[str, Any] = {}
        binding: dict[str, Any] = {}
        for name, row in sorted(table.items()):
            contract[name], binding[name] = self.operation(name, row)
        used = {self._endpoint_of(name, row) for name, row in table.items()}
        for id_ in sorted(used):
            if operation_name(id_) not in table:
                raise Refused(f"{id_}: none of its operations is named {operation_name(id_)}")
        return (
            {"models": dict(sorted(self._models.items())), "operations": contract},
            {"models": dict(sorted(self._model_bindings.items())), "operations": binding},
        )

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
        inputs, has_body = self._inputs(name, endpoint)
        closed, fixed = dict(row.get("closed", {})), dict(row.get("fixed", {}))
        paged, items = self._paging(name, endpoint, {i["wire"] for i in inputs})
        page_size = row.get("page_size")
        if page_size and not paged:
            raise Refused(f"{name}: `page_size`, but the endpoint does not serve pages")

        fields: list[dict[str, Any]] = []
        wires: list[dict[str, Any]] = []
        for entry in inputs:
            wire, place = entry["wire"], entry["in"]
            field = entry["field"]
            if closed.pop(wire, None):
                if field.get("required"):
                    raise Refused(f"{name}.{wire}: a required input cannot be closed")
                continue
            target = {"in": place, "wire": wire}
            if wire in fixed:
                wires.append(target | {"fixed": json.loads(fixed.pop(wire))})
                continue
            if paged and wire in _PAGE_DOCS:
                field["doc"] = (_ONE_PAGE_DOCS if page_size else _PAGE_DOCS)[wire]
                if page_size:
                    field["default"] = 1 if wire == "page" else page_size
            fields.append(field)
            wires.append({"name": field["name"]} | target | entry["how"])
        if left := closed.keys() | fixed.keys():
            raise Refused(f"{name}: no such inputs to close or fix: {sorted(left)}")
        fields += [{"name": extra} | how for extra, how in row.get("extra", {}).items()]
        fields.sort(key=lambda field: not field.get("required"))
        names = [field["name"] for field in fields]
        if twice := sorted({n for n in names if names.count(n) > 1}):
            raise Refused(f"{name}: two inputs would be named {twice}")

        doc = row.get("doc") or "\n\n".join(
            _text(endpoint[key]) for key in ("summary", "description") if endpoint.get(key)
        )
        if not doc:
            raise Refused(f"{name}: no description")
        binding: dict[str, Any] = {"method": endpoint["method"], "path": endpoint["path"]}
        binding["response"] = self._response(name, endpoint, row.get("response"))
        if has_body:
            binding["body"] = "json"
        if paged and not page_size:
            binding["paged"] = True
        if items:
            binding["items"] = items
        binding["inputs"] = wires
        return {"group": row["group"], "doc": doc, "inputs": fields}, binding

    def _inputs(self, name: str, endpoint: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        entries: list[dict[str, Any]] = []
        body: dict[str, Any] | None = None
        for parameter in endpoint.get("parameters", []):
            wire, place = parameter["name"], parameter["in"]
            where = f"{name}.{wire}"
            if place == "body":
                body = parameter
                continue
            if place not in ("path", "query"):
                raise Refused(f"{where}: unknown place {place!r}")
            many = parameter.get("type") == "array"
            if many and (place, parameter.get("collectionFormat")) != ("query", "multi"):
                raise Refused(f"{where}: unknown way to send a list")
            if parameter.get("x-nullable"):
                raise Refused(f"{where}: a {place} input cannot carry null")
            field, how = self._field(parameter, bool(parameter.get("required")), where, wire)
            if place == "path" and wire in ("owner", "repo"):
                field.pop("doc", None)  # repeats the name
            entries.append({"wire": wire, "in": place, "field": field, "how": how})
        if body is None:
            return entries, False
        if endpoint.get("consumes", ["application/json"]) != ["application/json"]:
            raise Refused(f"{name}: unknown body type {endpoint['consumes']}")
        definition = self._resolve(body["schema"])
        if "properties" not in definition:
            raise Refused(f"{name}: the body is not an object with known fields")
        taken = {entry["field"]["name"] for entry in entries}
        for wire, schema in definition["properties"].items():
            required = wire in definition.get("required", [])
            field, how = self._field(schema, required, f"{name}.{wire}", wire)
            if field["name"] in taken:
                field["name"] = f"body_{field['name']}"
            entries.append({"wire": wire, "in": "body", "field": field, "how": how})
        return entries, True

    def _resolve(self, schema: dict[str, Any]) -> dict[str, Any]:
        while "$ref" in schema:
            schema = self._definitions[schema["$ref"].rsplit("/", 1)[1]]
        return schema

    def _field(
        self, schema: dict[str, Any], required: bool, where: str, wire: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        field: dict[str, Any] = {"name": public_name(wire), "type": self._type(schema, where)}
        if required:
            field["required"] = True
        if schema.get("x-nullable"):
            field["nullable"] = True
        if "minimum" in schema:
            field["min"] = schema["minimum"]
        doc = [_text(schema.get("description", ""))]
        if "default" in schema:
            doc.append(f"Default: {json.dumps(schema['default'])}")
        if field["type"] == "datetime":
            doc.append("RFC 3339 with an offset, such as 2026-01-31T00:00:00Z")
        if text := ". ".join(part.removesuffix(".") for part in doc if part):
            field["doc"] = f"{text}."
        how = {}
        if encoding := schema.get("x-encoding"):
            if encoding != "base64" or field["type"] != "string":
                raise Refused(f"{where}: unknown encoding {encoding!r} of {field['type']}")
            how["encoding"] = encoding
        return field, how

    def _type(self, schema: dict[str, Any], where: str) -> Any:
        if "$ref" in schema:
            name = schema["$ref"].rsplit("/", 1)[1]
            definition = self._definitions[name]
            if "properties" not in definition:
                return self._type(definition, where)
            self._model(name, definition)
            return {"model": name}
        if unknown := schema.keys() - _USED - _IGNORED:
            raise Refused(f"{where}: unknown keys {sorted(unknown)}")
        kind, form = schema.get("type"), schema.get("format")
        if kind == "array":
            return {"list": self._type(schema["items"], where)}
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
            field, how = self._field(schema, required, f"{name}.{wire}", wire)
            fields.append(field)
            wires.append({"name": field["name"], "wire": wire} | how)

    def _success(self, endpoint: dict[str, Any]) -> dict[str, Any]:
        """The schema of the successful answer, or {} if there is none."""
        code = min(code for code in endpoint["responses"] if code.startswith("2"))
        response = endpoint["responses"][code]
        if "$ref" in response:
            response = self._responses[response["$ref"].rsplit("/", 1)[1]]
        return self._resolve(response.get("schema", {}))

    def _paging(
        self, name: str, endpoint: dict[str, Any], wires: set[str]
    ) -> tuple[bool, str | None]:
        """Whether the endpoint serves pages, and the field that holds the items, if any."""
        if endpoint["method"] != "GET" or not {"page", "limit"} <= wires:
            return False, None
        answer = self._success(endpoint)
        if answer.get("type") == "array":
            return True, None
        fields = answer.get("properties", {}).items()
        lists = [field for field, schema in fields if schema.get("type") == "array"]
        if len(lists) != 1:
            raise Refused(f"{name}: cannot tell which field of a page holds the items: {lists}")
        return True, lists[0]

    def _response(self, name: str, endpoint: dict[str, Any], decided: str | None) -> str:
        produces = endpoint.get("produces", ["application/json"])
        known = {"application/json": "json", "text/plain": "text", "text/html": "text"}
        by_spec = known.get(produces[0]) if len(produces) == 1 else None
        if decided not in (None, "json", "text") or decided == by_spec is not None:
            raise Refused(f"{name}: `response` is unknown or repeats the spec")
        if (response := decided or by_spec) is None:
            raise Refused(f"{name}: unknown response type {produces}; decide it in the table")
        return response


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
    amend(spec, tomllib.loads((HERE / "amendments.toml").read_text("utf-8")))
    contract, binding = Generator(spec).run(
        tomllib.loads((HERE / "operations.toml").read_text("utf-8"))
    )
    return {
        GENERATED / "contract.json": f"{render(contract)}\n",
        GENERATED / "binding.json": f"{render(binding)}\n",
    }


if __name__ == "__main__":
    for path, text in generate().items():
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, "utf-8")
        print(f"wrote {path.relative_to(HERE.parent)}")
