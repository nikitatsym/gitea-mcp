"""Build the operations from the two generated files and join the manual code to them.

contract.json says what a caller may pass, binding.json where the server sends it.
"""

import functools
import json
import operator
from collections.abc import Iterable, Mapping
from datetime import date
from importlib.resources import files
from types import GenericAlias
from typing import Annotated, Any, ClassVar, Literal, Self

from mcp_plinth import UNSET, APIError, Group, InputFile, Operation
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    create_model,
    model_validator,
)
from pydantic_core import ErrorDetails, InitErrorDetails, PydanticCustomError

from .config import NOT_PUBLIC, allow_public, brief_max
from .core import get_client
from .hooks import AFTER, AFTER_ERROR, BEFORE, LOGIN
from .prepare import brief_of
from .wire import Binding, Input, call
from .wire import Field as WireField

_SCALARS: dict[str, Any] = {
    "string": str,
    "int": int,
    "bool": bool,
    "datetime": AwareDatetime,  # Gitea refuses a time without an offset
    "date": date,
    "file": InputFile,
}


# How JSON Schema says that a value is not empty; 0 is the empty integer, false the empty boolean.
_NOT_EMPTY: dict[str, dict[str, Any]] = {
    "string": {"minLength": 1},
    "int": {"minimum": 1},
    "bool": {"const": True},
    "list": {"minItems": 1},
    "any": {"minItems": 1},
    "map": {"minProperties": 1},
}
_RULES = {"needed_if", "only_if", "on_if", "not_with", "unless_public"}


class _Object(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Params(_Object):
    _closed: ClassVar[Mapping[str, str]] = {}
    """The inputs of Gitea that the operation does not take, and why."""

    @classmethod
    def model_validate_json(cls, *args: Any, **kwargs: Any) -> Self:
        """Say why, if the operation does not take an input that Gitea has."""
        try:
            return super().model_validate_json(*args, **kwargs)
        except ValidationError as exc:
            errors = [
                InitErrorDetails(
                    type=PydanticCustomError("refused", "{why}", {"why": cls._why(error)}),
                    loc=error["loc"],
                    input=error["input"],
                )
                for error in exc.errors()
            ]
            raise ValidationError.from_exception_data(cls.__name__, errors) from None

    @classmethod
    def _why(cls, error: ErrorDetails) -> str:
        reason = cls._closed.get(str(error["loc"][0])) if error["loc"] else None
        return reason or error["msg"]


def _not_empty(advice: str, value: Any) -> Any:
    if value:
        return value
    what = json.dumps(value) if isinstance(value, int) else "empty"
    raise PydanticCustomError("empty", "must not be {what}: {advice}", {"what": what, "advice": advice})


def _not_larger(max_bytes: int, value: InputFile) -> InputFile:
    if value.size > max_bytes:
        sizes = {"size": value.size, "max_bytes": max_bytes}
        raise PydanticCustomError("too_large", "has {size} bytes, more than the limit of {max_bytes}", sizes)
    return value


def _every_key(keys: list[str], advice: str, value: dict[str, Any]) -> dict[str, Any]:
    if missing := [key for key in keys if key not in value]:
        what = {"missing": ", ".join(missing), "advice": advice}
        raise PydanticCustomError("every_key", "misses {missing}: {advice}", what)
    return value


def _with_brief(longest: int, value: str) -> str:
    brief = brief_of(value)
    if not brief:
        raise PydanticCustomError(
            "no_brief", "must contain a <brief>summary</brief> of at most {longest} characters", {"longest": longest}
        )
    if len(brief) > longest:
        sizes = {"length": len(brief), "longest": longest}
        raise PydanticCustomError("long_brief", "the <brief> has {length} characters, at most {longest} are taken", sizes)
    return value


def _limit(field: dict[str, Any]) -> dict[str, Any]:
    """What `field` must be on a server that makes nothing public, {} if that is open."""
    return {} if allow_public() else field.get("unless_public", {})


def _broken_rules(given: BaseModel, fields: Iterable[dict[str, Any]]) -> list[str]:
    """What the rules between the inputs of one object say against `given`."""
    passed = given.model_fields_set

    def unmet(conditions: Mapping[str, Any]) -> list[str]:
        return [
            f"{name} is {'given' if values == 'given' else ' or '.join(map(json.dumps, values))}"
            for name, values in conditions.items()
            if not (name in passed if values == "given" else getattr(given, name) in values)
        ]

    broken = []
    for field in fields:
        name = field["name"]
        if limit := _limit(field):
            fits = getattr(given, name) == limit["is"] if name in passed else not limit.get("required")
            if not fits:
                broken.append(f"{name} must be {json.dumps(limit['is'])}, {NOT_PUBLIC}")
        if name not in passed:
            if (needed := field.get("needed_if")) and not unmet(needed):
                broken.append(f"{name} is needed")
            continue
        if "on_if" in field and getattr(given, name):
            if missing := unmet(field["on_if"]):
                broken.append(f"{name} is taken only if {' and '.join(missing)} in the same call")
        elif missing := unmet(field.get("only_if", {})):
            broken.append(f"{name} is taken only if {' and '.join(missing)}")
        if excluded := passed.intersection(field.get("not_with", ())):
            broken.append(f"pass either {name} or {' or '.join(sorted(excluded))}, not both")
    return broken


class _Models:
    """The contract's types as Pydantic ones."""

    def __init__(self, definitions: Mapping[str, list[dict[str, Any]]]) -> None:
        self._definitions = definitions
        self._built: dict[str, type[BaseModel]] = {}

    def params(
        self, name: str, fields: list[dict[str, Any]], closed: list[dict[str, str]]
    ) -> type[BaseModel]:
        """The inputs of an operation."""
        model = self._model(name, fields, _Params, [])
        model._closed = {field["name"]: field["why"] for field in closed}
        return model

    def _model[M: BaseModel](
        self, name: str, fields: list[dict[str, Any]], base: type[M], labels: list[str]
    ) -> type[M]:
        """A refusal by a rule calls the object by its fields `labels`."""
        spec: dict[str, Any] = {field["name"]: self._field(field) for field in fields}
        ruled = [field for field in fields if _RULES & field.keys()]
        validators: dict[str, Any] = {}

        def follow_rules(given: BaseModel) -> BaseModel:
            if broken := _broken_rules(given, ruled):
                label = ", ".join(f"{field} {getattr(given, field)!r}" for field in labels)
                why = f"{label}{': ' if label else ''}{'; '.join(broken)}"
                raise PydanticCustomError("rule", "{why}", {"why": why})
            return given

        if ruled:
            validators["follow_rules"] = model_validator(mode="after")(follow_rules)
        shown = {}
        if any(_limit(field).get("required") for field in fields):
            needed = [f["name"] for f in fields if f.get("required") or _limit(f).get("required")]
            shown = {"json_schema_extra": {"required": needed}}
        return create_model(
            name, __base__=base, __validators__=validators, __cls_kwargs__=shown, **spec
        )

    def _field(self, field: dict[str, Any]) -> tuple[Any, Any]:
        type_, doc = field["type"], field.get("doc")
        kind = self._type(type_)
        required = field.get("required", False)
        extra: dict[str, Any] = {}
        if advice := field.get("empty"):
            kind = Annotated[kind, AfterValidator(functools.partial(_not_empty, advice))]
            extra |= _NOT_EMPTY[type_ if isinstance(type_, str) else next(iter(type_))]
        if max_bytes := field.get("max_bytes"):
            kind = Annotated[kind, AfterValidator(functools.partial(_not_larger, max_bytes))]
        if advice := field.get("every_key"):
            keys = type_["map"][0]["enum"]
            kind = Annotated[kind, AfterValidator(functools.partial(_every_key, keys, advice))]
            extra["required"] = keys
        if when := field.get("brief"):
            told = "Lists show the <brief>summary</brief> in it, if there is one."
            if longest := brief_max():
                kind = Annotated[kind, AfterValidator(functools.partial(_with_brief, longest))]
                required = when == "always"
                told = f"Include a <brief>summary</brief> of at most {longest} characters, which lists show."
            doc = f"{doc} {told}"
        if limit := _limit(field):
            extra["const"] = limit["is"]
            doc = f"{doc or ''} Must be {json.dumps(limit['is'])}: {NOT_PUBLIC}.".lstrip()
        if field.get("nullable"):
            kind = kind | None
        default = ... if required else field.get("default", UNSET)
        return kind, Field(
            default, description=doc, ge=field.get("min"), json_schema_extra=extra or None
        )

    def _type(self, node: Any) -> Any:
        if isinstance(node, str):
            return _SCALARS[node]
        ((kind, value),) = node.items()
        if kind == "list":
            return GenericAlias(list, self._type(value))
        if kind == "map":
            return GenericAlias(dict, tuple(map(self._type, value)))
        if kind == "any":
            return functools.reduce(operator.or_, map(self._type, value))
        if kind == "enum":
            return Literal[tuple(value)]
        if kind != "model":
            raise RuntimeError(f"the contract has an unknown type {kind!r}")
        if value not in self._built:
            fields = self._definitions[value]
            labels = [field["name"] for field in fields if field.get("required")]
            self._built[value] = self._model(value, fields, _Object, labels)
        return self._built[value]


def _run(name: str, binding: Binding, /, **values: Any) -> Any:
    for check in BEFORE.get(name, ()):
        check(values)
    login = LOGIN[name](values) if name in LOGIN else None
    try:
        answer = call(get_client(), binding, values, login)
    except APIError as exc:
        if name not in AFTER_ERROR:
            raise
        lowest, told = AFTER_ERROR[name]
        if exc.status < lowest:
            raise
        raise APIError(exc.status, exc.method, exc.path, f"{exc.body}\n{told}") from exc
    result = answer.data
    for change in AFTER.get(name, ()):
        result = change(result, values)
    if answer.last is None:
        return result
    page = result if binding.fields else {"items": result}
    if answer.last:
        return page
    # Gitea reads a page below 1 as the first one.
    return page | {"next": values | {"page": max(values["page"], 1) + 1}}


def _binding(row: dict[str, Any], models: Mapping[str, tuple[WireField, ...]]) -> Binding:
    inputs = tuple(Input(place=target.pop("in"), **target) for target in row["inputs"])
    return Binding(
        method=row["method"],
        path=row["path"],
        inputs=inputs,
        models=models,
        body=row.get("body"),
        response=row["response"],
        pages=row.get("pages"),
        items=row.get("items"),
        fields=row.get("fields", False),
        end=row.get("end", "total"),
        redirects=row.get("redirects", False),
        max_bytes=row.get("max_bytes"),
        too_large=row.get("too_large", ""),
    )


def build(
    contract: dict[str, Any], bindings: dict[str, Any], groups: Mapping[str, Group]
) -> list[Operation]:
    hooked = BEFORE.keys() | AFTER.keys() | AFTER_ERROR.keys() | LOGIN.keys()
    if lost := hooked - contract["operations"].keys():
        raise RuntimeError(f"hooks of unknown operations: {sorted(lost)}")
    models = _Models(contract["models"])
    wire_models = {
        name: tuple(WireField(**field) for field in fields)
        for name, fields in bindings["models"].items()
    }
    return [
        Operation(
            name=name,
            group=groups[row["group"]],
            doc=row["doc"],
            params=models.params(f"{name}Params", row["inputs"], row.get("closed", [])),
            run=functools.partial(_run, name, _binding(bindings["operations"][name], wire_models)),
        )
        for name, row in contract["operations"].items()
    ]


def load(groups: Mapping[str, Group]) -> list[Operation]:
    generated = files(__package__) / "generated"
    contract, bindings = (
        json.loads((generated / name).read_text("utf-8"))
        for name in ("contract.json", "binding.json")
    )
    return build(contract, bindings, groups)
