"""The generator: its output is up to date, and what it does not understand stops it."""

from __future__ import annotations

import copy
import functools
import json
from typing import Any

import generate
import httpx2
import pytest
import spec as reader
from conftest import mock_client
from mcp_plinth import ToolError
from mcp_plinth.operation import bind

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
    return generate.Generator(copy.deepcopy(spec), amendments).run(table)


def _spec_with(change: dict[str, Any]) -> dict[str, Any]:
    spec = copy.deepcopy(SPEC)
    spec["definitions"]["ThingOption"]["properties"]["note"] = change
    return spec


def test_the_generated_files_are_up_to_date() -> None:
    old = [path.name for path, text in generate.generate().items() if path.read_text() != text]

    assert not old, f"{old} differ from what the spec and the tables give; run ./dev.py generate"


def _build(monkeypatch, spec: Any, amendments: dict[str, Any], answer: Any = None) -> Any:
    """ThingEdit generated from `spec`, its binding, and the list that collects its requests."""
    contract, binding = _generate(ROW, amendments, spec)
    monkeypatch.setattr(operations, "BEFORE", {})
    monkeypatch.setattr(operations, "AFTER", {})
    monkeypatch.setattr(operations, "AFTER_ERROR", {})
    monkeypatch.setattr(operations, "LOGIN", {})
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return answer or httpx2.Response(204)

    monkeypatch.setattr(operations, "get_client", functools.partial(mock_client, handler))
    (operation,) = operations.build(contract, binding, {"gitea_write": gitea_write})
    return operation, binding, requests


def test_names_that_python_or_the_request_forbid_are_changed_and_null_is_sent(monkeypatch) -> None:
    operation, _, requests = _build(
        monkeypatch, SPEC, {"ThingOption": {"note": {"nullable": True, "reason": "null deletes the note"}}}
    )
    params = operation.params(id=1, body_id=2, not_=False, note=None, skip_to="x")
    operation.run(**dict(params))

    assert str(requests[0].url).endswith("/api/v1/things/1?skip-to=x")
    assert json.loads(requests[0].content) == {"id": 2, "not": False, "note": None}


@pytest.mark.parametrize(
    ("schema", "message"),
    [
        ({"type": "string", "format": "duration"}, "unknown type 'string', format 'duration'"),
        ({"type": "object"}, "unknown type 'object'"),
    ],
)
def test_an_unknown_type_stops_the_generator_and_is_named(schema, message) -> None:
    with pytest.raises(generate.Refused, match=rf"^ThingEdit\.note: {message}"):
        _generate(ROW, {}, _spec_with(schema))


ALL_OF = {"allOf": [{"$ref": "#/definitions/ThingOption"}]}
EDIT = SPEC["paths"]["/things/{id}"]["post"]


def _at(place: str, key: str | int, value: Any) -> dict[str, Any]:
    """SPEC with `key` set at the place; the place is a path of keys with | between them."""
    spec = copy.deepcopy(SPEC)
    node: Any = spec
    for step in filter(None, place.split("|")):
        node = node[int(step) if isinstance(node, list) else step]
    node[key] = value
    return spec


LIST = {"type": "array", "items": {"type": "string"}}
LIST_IN_QUERY = LIST | {"name": "names", "in": "query", "collectionFormat": "multi"}

UNKNOWN = {
    "allOf beside the fields": (_at("definitions|ThingOption", "allOf", ALL_OF["allOf"]), "ThingOption", "allOf"),
    "allOf instead of the fields": (_at("definitions", "Other", ALL_OF), "Other", "allOf"),
    "allOf in a field": (_at("definitions|ThingOption|properties", "note", ALL_OF), "ThingOption.note", "allOf"),
    "free keys beside the fields": (
        _at("definitions|ThingOption", "additionalProperties", {"type": "string"}), "ThingOption", "additionalProperties",
    ),
    "a limit of a field": (_at("definitions|ThingOption|properties|note", "pattern", "^a"), "ThingOption.note", "pattern"),
    "a limit beside a reference": (
        _at("definitions|ThingOption|properties", "note", {"$ref": "#/definitions/Other", "maximum": 1}),
        "ThingOption.note", "maximum",
    ),
    "a limit of the items": (
        _at("definitions|ThingOption|properties", "note", {"type": "array", "items": {"type": "string", "maxLength": 1}}),
        r"ThingOption.note(\[\]|.items)", "maxLength",
    ),
    "a list without repetitions": (
        _at("definitions|ThingOption|properties", "note", LIST | {"uniqueItems": True}), "ThingOption.note", "uniqueItems",
    ),
    "a list without repetitions in the query": (
        _at("paths|/things/{id}|post|parameters", 1, LIST_IN_QUERY | {"uniqueItems": True}),
        "POST /things/{id}.* names", "uniqueItems",
    ),
    "a limit of the items in the query": (
        _at("paths|/things/{id}|post|parameters", 1, LIST_IN_QUERY | {"items": {"type": "string", "maxLength": 1}}),
        r"POST /things/{id}.* names(\[\]|.items)", "maxLength",
    ),
    "a needed field that is not there": (_at("definitions|ThingOption", "required", ["id", "gone"]), "ThingOption", "gone"),
    "a needed field without any": (
        _at("definitions", "Other", {"type": "object", "required": ["gone"]}), "Other", "required|gone",
    ),
    "an operationId twice": (_at("paths", "/other", {"get": EDIT}), "GET /other", "thingEdit.*POST /things/{id}"),
    "inputs of a whole path": (_at("paths|/things/{id}", "parameters", []), "/things/{id}", "parameters"),
    "a key of an operation": (_at("paths|/things/{id}|post", "requestBody", {}), "POST /things/{id}", "requestBody"),
    "a key of a query input": (
        _at("paths|/things/{id}|post|parameters|1", "maximum", 5), "POST /things/{id}.* skip-to", "maximum",
    ),
    "a body beside its reference": (
        _at("paths|/things/{id}|post|parameters|2|schema", "allOf", []), "POST /things/{id}.* body", "allOf",
    ),
    "a key of an answer": (_at("responses", "Thing", {"schema": ALL_OF}), "response Thing", "allOf"),
}


@pytest.mark.parametrize("read", [lambda spec: _generate(ROW, {}, spec), reader.endpoints], ids=["generator", "tests"])
@pytest.mark.parametrize("form", UNKNOWN)
def test_a_form_that_would_be_lost_is_named_by_both_readers(read, form: str) -> None:
    spec, where, what = UNKNOWN[form]
    where, what = (text.replace("{", r"\{").replace("}", r"\}") for text in (where, what))

    read(SPEC)
    with pytest.raises((generate.Refused, reader.UnknownForm), match=rf"^{where}(?![\w.]).*({what})"):
        read(spec)


PLACES = [{"name": "id", "in": "path", "type": "integer", "required": True}]
IN_FORM = {"name": "part", "in": "formData", "type": "file", "required": True}
FORM = ["multipart/form-data"]
BODY = EDIT["parameters"][2]


@pytest.mark.parametrize(
    ("inputs", "consumes", "message", "known"),
    [
        ([IN_FORM | {"type": "string"}], FORM, r"ThingEdit\.part: a form is sent only with a file", False),
        ([IN_FORM | {"required": False}], FORM, r"ThingEdit\.part: .*which has to be required", True),
        ([IN_FORM | {"in": "query"}], FORM, r"ThingEdit\.part: a file is sent in a form, or in JSON", False),
        ([IN_FORM, BODY], FORM, "ThingEdit: a form beside another body", False),
        ([IN_FORM], ["application/octet-stream"], r"ThingEdit: .*as one of \['application/octet-stream'\]", False),
        ([IN_FORM | {"in": "header"}], FORM, r"ThingEdit\.part: unknown place 'header'", False),
    ],
)
def test_a_file_goes_alone_in_a_form(inputs, consumes, message: str, known: bool) -> None:
    """The reader of the tests stops at the same, but for an input that an amendment can require."""
    good, bad = (_with({}, parameters=PLACES + given, consumes=as_) for given, as_ in (([IN_FORM], FORM), (inputs, consumes)))

    assert _generate(ROW, {}, good)[1]["operations"]["ThingEdit"]["body"] == "form"
    reader.endpoints(good)
    with pytest.raises(generate.Refused, match=f"^{message}"):
        _generate(ROW, {}, bad)
    if known:
        reader.endpoints(bad)
        return
    with pytest.raises(reader.UnknownForm, match="^POST /things/{id}: "):
        reader.endpoints(bad)


@pytest.mark.parametrize(
    ("amendment", "message"),
    [
        ({"type": "file"}, "a file is sent in a form, or in JSON as base64"),
        ({"type": "file", "encoding": "base64"}, "`max_bytes` is for a file in base64, .* needs one"),
        ({"type": "file", "encoding": "hex", "max_bytes": 9}, "unknown encoding 'hex' of file"),
        ({"encoding": "base64", "max_bytes": 9}, "`max_bytes` is for a file in base64"),
    ],
)
def test_a_file_inside_json_needs_base64_and_a_limit(amendment, message: str) -> None:
    with pytest.raises(generate.Refused, match=rf"^ThingEdit\.note: {message}"):
        _generate(ROW, {"ThingOption": {"note": amendment | {"reason": "r"}}})


def test_operation_ids_that_give_one_name_are_refused() -> None:
    other = _at("paths", "/other", {"get": EDIT | {"operationId": "ThingEdit"}})

    with pytest.raises(generate.Refused, match="^GET /other: the operationId ThingEdit is taken by POST "):
        _generate(ROW, {}, other)


def test_names_that_differ_by_case_only_are_refused() -> None:
    spec = _at("paths", "/other", {"get": EDIT | {"operationId": "thingEDIT"}})
    group = {"group": "gitea_write"}

    with pytest.raises(generate.Refused, match="^ThingEdit: its name differs from that of ThingEDIT by case only"):
        _generate({"ThingEdit": group, "ThingEDIT": group}, {}, spec)

    renamed = group | {"endpoint": "thingEDIT", "renamed": "r"}
    contract, binding = _generate({"ThingEdit": group, "ThingChange": renamed}, {}, spec)
    assert contract["operations"].keys() == {"ThingEdit", "ThingChange"}
    assert binding["operations"]["ThingChange"]["path"] == "/other"
    with pytest.raises(generate.Refused, match="^thingEDIT: none of its operations is named ThingEDIT"):
        _generate({"ThingEdit": group, "ThingChange": group | {"endpoint": "thingEDIT"}}, {}, spec)
    with pytest.raises(generate.Refused, match="^thingEdit: `renamed`, but ThingEdit is in the table too"):
        _generate({"ThingEdit": group, "ThingChange": renamed | {"endpoint": "thingEdit"}}, {}, spec)


@pytest.mark.parametrize(
    ("amendment", "message"),
    [
        ({"required": False, "reason": "r"}, "`required` changes nothing"),
        ({"required": True}, "no reason"),
        ({"max": 3, "reason": "r"}, "unknown keys"),
        ({"name": "note", "reason": "r"}, "`name` changes nothing"),
        ({"name": "a-b", "reason": "r"}, "`name` changes nothing or is not a name"),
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


def _with(change: dict[str, Any], **endpoint: Any) -> dict[str, Any]:
    """SPEC with other fields in the body, or other keys of the endpoint."""
    spec = copy.deepcopy(SPEC)
    spec["definitions"]["ThingOption"]["properties"] |= change
    spec["paths"]["/things/{id}"]["post"] |= endpoint
    return spec


def _call(monkeypatch, spec: Any, params: dict[str, Any], *, amendments=None, answer=None) -> Any:
    """Generate ThingEdit, call it and return the request and the result."""
    operation, _, requests = _build(monkeypatch, spec, amendments or {}, answer)
    result = operation.run(**bind(operation.name, operation.params, {"id": 1, "body_id": 2} | params, ""))
    return requests[0], result


def test_an_input_gets_another_name_for_the_caller_only(monkeypatch) -> None:
    amendments = {"ThingOption": {"note": {"name": "text", "reason": "r"}}}
    request, _ = _call(monkeypatch, SPEC, {"text": "x"}, amendments=amendments)

    assert json.loads(request.content) == {"id": 2, "note": "x"}
    with pytest.raises(ToolError, match="note - Extra inputs are not permitted"):
        _call(monkeypatch, SPEC, {"note": "x"}, amendments=amendments)
    with pytest.raises(generate.Refused, match=r"^ThingEdit: two inputs would be named \['text'\]"):
        _generate(ROW, amendments, _with({"text": {"type": "string"}}))


def test_a_map_can_need_every_key(monkeypatch) -> None:
    spec = _with({"units": {"type": "object", "additionalProperties": {"type": "string"}}})
    units = {"enum": ["r", "w"], "keys": ["code", "wiki"], "every_key": "pass the old ones too", "reason": "r"}
    amendments = {"ThingOption": {"units": units}}
    request, _ = _call(monkeypatch, spec, {"units": {"wiki": "r", "code": "w"}}, amendments=amendments)

    assert json.loads(request.content)["units"] == {"wiki": "r", "code": "w"}
    for given, missing in (({"code": "w"}, "wiki"), ({}, "code, wiki")):
        with pytest.raises(ToolError, match=f"units - misses {missing}: pass the old ones too"):
            _call(monkeypatch, spec, {"units": given}, amendments=amendments)
    with pytest.raises(generate.Refused, match=r"^ThingEdit\.units: `every_key` without `keys`"):
        _generate(ROW, {"ThingOption": {"units": {"every_key": "a", "reason": "r"}}}, spec)


@pytest.mark.parametrize("limit", [{"is": 1.5}, {"is": "x"}, {"is": True, "need": True}, {"required": True}])
def test_a_limit_of_what_is_public_has_to_fit_the_input(limit) -> None:
    with pytest.raises(generate.Refused, match=r"^ThingEdit\.not: `unless_public` does not fit the input"):
        _generate(ROW, {"ThingOption": {"not": {"unless_public": limit, "reason": "r"}}})


@pytest.mark.parametrize(("field", "brief"), [("text", "never"), ("flag", "always"), ("bare", "always")])
def test_a_brief_goes_with_a_described_text(field: str, brief: str) -> None:
    fields = {"text": {"type": "string", "description": "t"}, "flag": {"type": "boolean", "description": "f"}, "bare": {"type": "string"}}
    amendments = {"ThingOption": {field: {"brief": brief, "reason": "r"}}}

    with pytest.raises(generate.Refused, match=rf"^ThingEdit\.{field}: `brief` does not fit the input"):
        _generate(ROW, amendments, _with(fields))


def test_a_map_takes_its_keys_and_typed_values(monkeypatch) -> None:
    spec = _with({"config": {"type": "object", "additionalProperties": {"type": "string"}}})
    request, _ = _call(monkeypatch, spec, {"config": {"url": "u"}})

    assert json.loads(request.content)["config"] == {"url": "u"}
    with pytest.raises(ToolError, match="config.url - Input should be a valid string"):
        _call(monkeypatch, spec, {"config": {"url": 1}})


def test_a_day_takes_no_time(monkeypatch) -> None:
    spec = _with({"day": {"type": "string", "format": "date"}})
    request, _ = _call(monkeypatch, spec, {"day": "2026-01-31"})

    assert json.loads(request.content)["day"] == "2026-01-31"
    with pytest.raises(ToolError, match="day - Input should be a valid date"):
        _call(monkeypatch, spec, {"day": "2026-01-31T00:00:00Z"})


def test_an_untyped_list_has_to_be_amended() -> None:
    with pytest.raises(generate.Refused, match=r"^ThingEdit\.labels: unknown type None"):
        _generate(ROW, {}, _with({"labels": {"type": "array", "items": {}}}))


@pytest.mark.parametrize("items", [{}, {"type": "integer"}])
def test_a_list_takes_items_of_one_of_the_amended_types(monkeypatch, items) -> None:
    spec = _with({"labels": {"type": "array", "items": items}})
    amendments = {"ThingOption": {"labels": {"items": ["integer", "string"], "reason": "r"}}}

    for labels in ([7, 8], ["bug"], []):
        request, _ = _call(monkeypatch, spec, {"labels": labels}, amendments=amendments)
        assert json.loads(request.content)["labels"] == labels
    for labels in ([7, "bug"], [True]):
        with pytest.raises(ToolError, match="labels"):
            _call(monkeypatch, spec, {"labels": labels}, amendments=amendments)


@pytest.mark.parametrize(
    ("schema", "amendment", "good", "bad", "message"),
    [
        ({"type": "string"}, {"enum": ["a", "b"]}, "a", "c", "field - Input should be 'a' or 'b'"),
        (
            {"type": "array", "items": {"type": "string"}}, {"enum": ["a", "b"]},
            ["b", "a"], ["a", "c"], "field.1 - Input should be 'a' or 'b'",
        ),
        (
            {"type": "object", "additionalProperties": {"type": "string"}},
            {"enum": ["r", "w"], "keys": ["code", "wiki"]},
            {"code": "w"}, {"code": "x"}, "field.code - Input should be 'r' or 'w'",
        ),
        (
            {"type": "object", "additionalProperties": {"type": "string"}},
            {"enum": ["r", "w"], "keys": ["code", "wiki"]},
            {"wiki": "r"}, {"cod": "r"}, r"field.cod.\[key\] - Input should be 'code' or 'wiki'",
        ),
        ({"type": "string"}, {"empty": "omit it"}, " ", "", "field - must not be empty: omit it"),
        ({"type": "integer"}, {"empty": "omit it"}, -1, 0, "field - must not be 0: omit it"),
        ({"type": "boolean"}, {"empty": "omit it"}, True, False, "field - must not be false: omit it"),
        (
            {"type": "array", "items": {"type": "string"}}, {"empty": "omit it"},
            [""], [], "field - must not be empty: omit it",
        ),
    ],
)
def test_an_amendment_limits_the_values(monkeypatch, schema, amendment, good, bad, message) -> None:
    amendments = {"ThingOption": {"field": amendment | {"reason": "r"}}}
    request, _ = _call(monkeypatch, _with({"field": schema}), {"field": good}, amendments=amendments)

    assert json.loads(request.content)["field"] == good
    with pytest.raises(ToolError, match=message):
        _call(monkeypatch, _with({"field": schema}), {"field": bad}, amendments=amendments)


KIND = {"type": "string", "enum": ["add", "move", "drop"]}
FILE = {
    "type": "object",
    "required": ["kind", "path"],
    "properties": {"kind": KIND, **{name: {"type": "string"} for name in ("path", "from", "text", "link")}},
}
RULES = {
    "from": {"needed_if": {"kind": ["move"]}, "only_if": {"kind": ["move"]}, "reason": "r"},
    "text": {"only_if": {"kind": ["add", "move"], "path": "given"}, "not_with": ["link"], "reason": "r"},
}


@pytest.mark.parametrize(
    ("given", "why"),
    [
        ({"kind": "drop"}, None),
        ({"kind": "move", "from_": "b", "text": ""}, None),
        ({"kind": "move"}, "from_ is needed"),
        ({"kind": "add", "from_": "b"}, 'from_ is taken only if kind is "move"'),
        ({"kind": "drop", "text": "t"}, 'text is taken only if kind is "add" or "move"'),
        ({"kind": "add", "text": "t", "link": "l"}, "pass either text or link, not both"),
        ({"kind": "drop", "text": "t", "from_": "b"}, 'kind is "move"; text is taken only if kind is "add"'),
    ],
)
@pytest.mark.parametrize("nested", [False, True])
def test_the_rules_between_inputs(monkeypatch, nested, given, why) -> None:
    given = {"path": "a"} | given
    sent = {name.rstrip("_"): value for name, value in given.items()}
    if nested:
        spec = _with({"files": {"type": "array", "items": {"$ref": "#/definitions/File"}}})
        spec["definitions"]["File"] = FILE
        amendments = {"File": RULES}
        params, body = {"files": [{"kind": "drop", "path": "z"}, given]}, [{"kind": "drop", "path": "z"}, sent]
    else:
        spec, amendments, params, body = _with(FILE["properties"]), {"ThingOption": RULES}, given, sent

    if why is None:
        request, _ = _call(monkeypatch, spec, params, amendments=amendments)
        data = json.loads(request.content)
        assert (data["files"] if nested else data | body) == (body if nested else data)
        return
    label = f"files.1 - kind '{given['kind']}', path 'a': " if nested else "params - "
    with pytest.raises(ToolError, match=f"  - {label}(.*; |.*){why}"):
        _call(monkeypatch, spec, params, amendments=amendments)


def test_a_rule_is_told_in_the_description() -> None:
    contract, _ = _generate(ROW, {"ThingOption": RULES}, _with(FILE["properties"]))
    docs = {field["name"]: field.get("doc") for field in contract["operations"]["ThingEdit"]["inputs"]}

    assert docs["from_"] == "Needed if kind is move, refused otherwise."
    assert docs["text"] == "Taken only if kind is add or move and path is given. Not together with link."


@pytest.mark.parametrize(
    ("amendment", "closed", "message"),
    [
        ({"only_if": {"gone": "given"}}, {}, r"`only_if` names \['gone'\]"),
        ({"not_with": ["note"]}, {"note": "r"}, r"`not_with` names \['note'\]"),
        ({"needed_if": {"kind": ["mvoe"]}}, {}, "kind does not take the values of `needed_if`"),
        ({"only_if": {"note": ["x"]}}, {}, "note does not take the values of `only_if`"),
        ({"only_if": {"not": []}}, {}, "not_ does not take the values of `only_if`"),
        ({"enum": ["add"]}, {}, "the spec lists the values itself"),
    ],
)
def test_a_rule_that_does_not_fit_the_inputs_is_refused(amendment, closed, message) -> None:
    spec = _with({"kind": KIND})
    target = "kind" if "enum" in amendment else "id"
    amendments = {"ThingOption": {target: amendment | {"reason": "r"}}}

    with pytest.raises(generate.Refused, match=message):
        _generate({"ThingEdit": ROW["ThingEdit"] | {"closed": closed}}, amendments, spec)


def test_an_operation_amends_its_body_for_itself_only() -> None:
    spec = copy.deepcopy(SPEC)
    other = copy.deepcopy(spec["paths"]["/things/{id}"]["post"]) | {"operationId": "thingMake"}
    spec["paths"]["/things/{id}/copy"] = {"post": other}
    table = ROW | {"ThingMake": {"group": "gitea_write"}}
    amendments = {
        "thingEdit": {"note": {"required": True, "reason": "r"}},
        "ThingOption": {"note": {"doc": "Shared."}},
    }

    contract, _ = _generate(table, amendments, spec)

    note = {"name": "note", "type": "string"}
    inputs = {name: row["inputs"] for name, row in contract["operations"].items()}
    assert note | {"required": True, "doc": "Shared."} in inputs["ThingEdit"]
    assert note | {"doc": "Shared."} in inputs["ThingMake"]


def test_a_row_amends_its_operation_and_leaves_the_others_of_the_endpoint() -> None:
    row = {"group": "gitea_write", "endpoint": "thingEdit"}
    amend = {"note": {"required": True, "empty": "write one", "reason": "r"}, "skip-to": {"doc": "Where to go."}}
    amendments = {"ThingOption": {"note": {"doc": "Shared."}}}

    contract, _ = _generate(ROW | {"ThingNote": row | {"amend": amend}}, amendments)

    inputs = {
        name: {field["name"]: field for field in operation["inputs"]}
        for name, operation in contract["operations"].items()
    }
    own = {"required": True, "empty": "write one", "doc": "Shared. Not empty: write one."}
    assert inputs["ThingNote"]["note"] == {"name": "note", "type": "string"} | own
    assert inputs["ThingNote"]["skip_to"]["doc"] == "Where to go."
    assert inputs["ThingEdit"]["note"] == {"name": "note", "type": "string", "doc": "Shared."}
    assert "doc" not in inputs["ThingEdit"]["skip_to"]
    for change, message in [
        ({"note": {"doc": "Shared."}}, "note: `description` changes nothing"),
        ({"note": {"required": True}}, "note: no reason"),
        ({"gone": {"doc": "x"}}, "gone: the spec has no such input"),
    ]:
        with pytest.raises(generate.Refused, match=rf"^amendment thingEdit\.{message}"):
            _generate(ROW | {"ThingNote": row | {"amend": change}}, amendments)


def test_a_refusal_does_not_repeat_the_other_inputs(monkeypatch) -> None:
    """One of them may be a secret."""
    amendments = {"ThingOption": {"note": {"required": True, "reason": "r"}}}

    with pytest.raises(ToolError, match="note - Field required") as refusal:
        _call(monkeypatch, SPEC, {"skip_to": "s3cret"}, amendments=amendments)
    assert "s3cret" not in str(refusal.value)


def test_an_amendment_corrects_a_type(monkeypatch) -> None:
    amendments = {"ThingOption": {"note": {"type": "integer", "reason": "r"}}}
    request, _ = _call(monkeypatch, SPEC, {"note": 7}, amendments=amendments)

    assert json.loads(request.content)["note"] == 7


def test_a_text_body_is_sent_as_it_is(monkeypatch) -> None:
    body = {"name": "body", "in": "body", "required": True, "schema": {"type": "string"}}
    spec = copy.deepcopy(SPEC)
    spec["paths"] = {
        "/raw": {
            "post": {
                "operationId": "thingEdit",
                "summary": "Render",
                "consumes": ["text/plain"],
                "parameters": [body],
                "responses": {"204": {"description": "done"}},
            }
        }
    }
    operation, _, requests = _build(monkeypatch, spec, {})
    operation.run(body="# Title")

    assert (requests[0].content, requests[0].headers["content-type"]) == (b"# Title", "text/plain")


@pytest.mark.parametrize(
    ("answer", "result"),
    [
        (httpx2.Response(200, json={"a": 1}), {"a": 1}),
        (httpx2.Response(200, text="diff --git"), "diff --git"),
    ],
)
def test_an_endpoint_of_two_content_types_is_read_by_the_one_it_answers(
    monkeypatch, answer, result
) -> None:
    spec = _with({}, produces=["application/json", "text/plain"])

    assert _call(monkeypatch, spec, {}, answer=answer)[1] == result


def test_a_deprecated_input_has_to_be_closed() -> None:
    spec = _with({"old": {"type": "string", "x-deprecated": True}})

    with pytest.raises(generate.Refused, match=r"^ThingEdit\.old: the spec deprecates it"):
        _generate(ROW, {}, spec)
    contract, _ = _generate({"ThingEdit": ROW["ThingEdit"] | {"closed": {"old": "r"}}}, {}, spec)
    assert "old" not in [field["name"] for field in contract["operations"]["ThingEdit"]["inputs"]]


def test_an_amendment_declares_the_body_that_the_spec_leaves_out(monkeypatch) -> None:
    schema = {"required": ["key"], "properties": {"key": {"type": "string"}}}
    amendments = {"thingEdit": {"body": {"schema": schema, "reason": "r"}}}
    spec = copy.deepcopy(SPEC)
    del spec["paths"]["/things/{id}"]["post"]["parameters"][2]

    contract, binding = _generate(ROW, amendments, spec)
    assert [field["name"] for field in contract["operations"]["ThingEdit"]["inputs"]] == ["id", "key", "skip_to"]
    assert binding["operations"]["ThingEdit"]["body"] == "json"
    with pytest.raises(generate.Refused, match="the spec declares it already"):
        _generate(ROW, amendments)


LIST_SPEC: dict[str, Any] = {
    "paths": {
        "/things": {
            "get": {
                "operationId": "thingList",
                "summary": "List",
                "responses": {"200": {"schema": {"type": "array", "items": {"type": "string"}}}},
            }
        }
    },
    "definitions": {},
    "responses": {},
}


def test_an_amendment_declares_an_input_that_the_spec_leaves_out() -> None:
    row = {"ThingList": {"group": "gitea_read"}}
    amendments = {
        "thingList": {n: {"query": "integer", "reason": "r"} for n in ("page", "limit")}
    }

    whole, _ = _generate(row, {}, LIST_SPEC)
    contract, binding = _generate(row, amendments, LIST_SPEC)

    assert whole["operations"]["ThingList"]["inputs"] == []
    inputs = contract["operations"]["ThingList"]["inputs"]
    assert [(field["name"], field["type"]) for field in inputs] == [("page", "int"), ("limit", "int")]
    assert binding["operations"]["ThingList"]["pages"] == "all"
    twice = copy.deepcopy(LIST_SPEC)
    declared = [{"name": "page", "in": "query", "type": "integer"}]
    twice["paths"]["/things"]["get"]["parameters"] = declared
    with pytest.raises(generate.Refused, match="^amendment thingList.page: the spec declares it already"):
        _generate(row, amendments, twice)


@pytest.mark.parametrize(
    ("row", "message"),
    [
        ({"whole": True}, "`page` is not closed"),
        ({"page_size": 20, "closed": {"limit": "r"}}, "the endpoint takes none"),
        ({"end": "never"}, "unknown `end` 'never'"),
        ({"end": "link", "closed": {"page": "r"}}, "the endpoint does not serve pages"),
    ],
)
def test_a_row_that_does_not_fit_a_list_is_refused(row, message) -> None:
    spec = copy.deepcopy(LIST_SPEC)
    page = [{"name": n, "in": "query", "type": "integer"} for n in ("page", "limit")]
    spec["paths"]["/things"]["get"]["parameters"] = page

    with pytest.raises(generate.Refused, match=f"^ThingList: .*{message}"):
        _generate({"ThingList": {"group": "gitea_read"} | row}, {}, spec)


def test_only_the_last_segment_of_a_path_can_be_omitted() -> None:
    spec = copy.deepcopy(SPEC)
    spec["paths"]["/things/{id}/sub"] = spec["paths"].pop("/things/{id}")
    amendments = {"thingEdit": {"id": {"required": False, "reason": "r"}}}

    with pytest.raises(generate.Refused, match=r"^ThingEdit\.id: only the last segment"):
        _generate(ROW, amendments, spec)


def test_a_hook_of_an_unknown_operation_stops_the_server(monkeypatch) -> None:
    monkeypatch.setitem(operations.AFTER, "RepoSerch", [])

    with pytest.raises(RuntimeError, match=r"hooks of unknown operations: \['RepoSerch'\]"):
        operations.load(groups)


def test_the_server_sends_a_default_that_the_caller_can_see_and_change(monkeypatch) -> None:
    amendments = {"ThingOption": {"not": {"default": True, "reason": "r"}}}
    spec = _with({"not": {"type": "boolean", "default": False}})

    for given, sent in (({}, True), ({"not_": False}, False)):
        request, _ = _call(monkeypatch, spec, given, amendments=amendments)
        assert json.loads(request.content)["not"] is sent
    contract, _ = _generate(ROW, amendments, spec)
    (field,) = (f for f in contract["operations"]["ThingEdit"]["inputs"] if f["name"] == "not_")
    assert field == {"name": "not_", "type": "bool", "default": True}


@pytest.mark.parametrize(
    ("amendments", "message"),
    [
        ({"ThingOption": {"not": {"default": False}}}, "`default` changes nothing"),
        ({"ThingOption": {"note": {"default": "x"}}}, "`default` does not fit the input"),
        ({"ThingOption": {"not": {"default": True, "required": True}}}, "`default` does not fit the input"),
        ({"File": {"on": {"default": True}}}, r"File\.on: `default` and `filled` do not work inside an object"),
        ({"File": {"on": {"filled": "x"}}}, r"File\.on: `default` and `filled` do not work inside an object"),
    ],
)
def test_a_default_that_would_be_lost_is_refused(amendments, message) -> None:
    spec = _with({"not": {"type": "boolean", "default": False}, "file": {"$ref": "#/definitions/File"}})
    spec["definitions"]["File"] = {"type": "object", "properties": {"on": {"type": "boolean"}}}
    amendments = {owner: {name: how | {"reason": "r"} for name, how in of.items()} for owner, of in amendments.items()}

    with pytest.raises(generate.Refused, match=message):
        _generate(ROW, amendments, spec)


def test_an_input_that_the_server_fills_in_can_be_omitted_anywhere() -> None:
    spec = copy.deepcopy(SPEC)
    spec["paths"]["/things/{id}/sub"] = spec["paths"].pop("/things/{id}")
    amendments = {"thingEdit": {"id": {"filled": "your own thing", "reason": "r"}}}

    contract, _ = _generate(ROW, amendments, spec)

    (field,) = (f for f in contract["operations"]["ThingEdit"]["inputs"] if f["name"] == "id")
    assert field == {"name": "id", "type": "int", "doc": "Default: your own thing."}


def test_every_endpoint_needs_a_row_and_one_row_can_serve_two() -> None:
    spec = copy.deepcopy(SPEC)
    spec["paths"]["/things"] = {"post": EDIT | {"operationId": "thingAdd", "parameters": EDIT["parameters"][1:]}}
    optional = {"thingEdit": {"id": {"required": False, "reason": "r"}}}
    both = {"ThingEdit": ROW["ThingEdit"] | {"also": "thingAdd"}}

    _generate(both, optional, spec)
    with pytest.raises(generate.Refused, match=r"^no operation serves \['thingAdd'\]"):
        _generate(ROW, optional, spec)
    with pytest.raises(generate.Refused, match="^ThingEdit: `also`, but the last segment of the path is required"):
        _generate(both, {}, spec)
    with pytest.raises(generate.Refused, match="^ThingEdit: `also` names thingEdit, which is not POST /things"):
        _generate({"ThingEdit": ROW["ThingEdit"] | {"also": "thingEdit"}}, optional, spec)
    spec["paths"]["/things"]["post"]["parameters"] = []
    with pytest.raises(generate.Refused, match="^ThingEdit: `also` names thingAdd, which has other inputs"):
        _generate(both, optional, spec)


def test_a_row_can_close_an_endpoint_for_a_reason() -> None:
    spec = _at("paths", "/other", {"post": EDIT | {"operationId": "thingAdd"}})
    closed = {"ThingAdd": {"closed": "ThingEdit does it too."}}

    contract, binding = _generate(ROW | closed, {}, spec)

    assert contract["operations"].keys() == binding["operations"].keys() == {"ThingEdit"}
    for table, message in [
        (ROW | {"ThingAdd": {"closed": " "}}, "ThingAdd: a closed endpoint has a reason and nothing else"),
        (ROW | {"ThingAdd": closed["ThingAdd"] | ROW["ThingEdit"]}, "ThingAdd: a closed endpoint has a reason and nothing else"),
        (ROW | closed | {"ThingGone": {"closed": "r"}}, "ThingGone: the spec has no operation ThingGone"),
        (closed | {"ThingEdit": {"closed": "r"}, "ThingMake": ROW["ThingEdit"] | {"endpoint": "thingEdit", "renamed": "r"}}, r"\['thingEdit'\] are closed, but an operation serves them"),
    ]:
        with pytest.raises(generate.Refused, match=f"^{message}"):
            _generate(table, {}, spec)


SWITCHES = {"on": {"type": "boolean"}, "only": {"type": "boolean"}, "names": {"type": "array", "items": {"type": "string"}}}
SWITCH_RULES = {
    "only": {"only_if": {"on": "given"}, "on_if": {"on": [True]}, "reason": "r"},
    "names": {"on_if": {"on": [True]}, "reason": "r"},
}


@pytest.mark.parametrize(
    ("given", "why"),
    [
        ({"on": True, "only": True, "names": ["a"]}, None),
        ({"on": False, "only": False, "names": []}, None),
        ({"names": []}, None),
        ({"only": True}, "only is taken only if on is true in the same call"),
        ({"on": False, "only": True}, "only is taken only if on is true in the same call"),
        ({"only": False}, "only is taken only if on is given"),
        ({"names": ["a"]}, "names is taken only if on is true in the same call"),
    ],
)
def test_a_rule_for_what_an_input_turns_on(monkeypatch, given, why) -> None:
    amendments = {"ThingOption": SWITCH_RULES}
    if why is None:
        request, _ = _call(monkeypatch, _with(SWITCHES), given, amendments=amendments)
        assert json.loads(request.content) == {"id": 2} | given
        return
    with pytest.raises(ToolError, match=f"  - params - {why}( |$)"):
        _call(monkeypatch, _with(SWITCHES), given, amendments=amendments)


def test_a_rule_for_what_an_input_turns_on_is_told_and_fits_what_has_an_off() -> None:
    contract, _ = _generate(ROW, {"ThingOption": SWITCH_RULES}, _with(SWITCHES))
    docs = {field["name"]: field.get("doc") for field in contract["operations"]["ThingEdit"]["inputs"]}

    assert docs["only"] == "Taken only if on is given. true is taken only if on is true."
    assert docs["names"] == "A list with items is taken only if on is true."
    with pytest.raises(generate.Refused, match=r"^ThingEdit\.note: `on_if` is for a boolean or a list"):
        _generate(ROW, {"ThingOption": {"note": SWITCH_RULES["names"]}}, _with(SWITCHES))


@pytest.mark.parametrize("row", [{"max_bytes": 9, "response": "bytes"}, {"max_bytes": 9, "too_large": "a", "response": "file"}])
def test_a_limit_of_an_answer_comes_with_advice_and_for_bytes_only(row) -> None:
    with pytest.raises(generate.Refused, match="^ThingEdit: `max_bytes` and `too_large` go together"):
        _generate({"ThingEdit": ROW["ThingEdit"] | row}, {})
