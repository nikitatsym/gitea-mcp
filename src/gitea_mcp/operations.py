"""Build the operations from the two generated files and join the manual code to them.

contract.json says what a caller may pass, binding.json where the server sends it.
"""

import functools
import json
from collections.abc import Mapping
from importlib.resources import files
from typing import Any, Literal

from mcp_plinth import UNSET, Group, Operation
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, create_model

from .core import get_client
from .hooks import AFTER, BEFORE
from .wire import Binding, Input, call
from .wire import Field as WireField

_SCALARS: dict[str, Any] = {
    "string": str,
    "int": int,
    "bool": bool,
    "datetime": AwareDatetime,  # Gitea refuses a time without an offset
}


class _Models:
    """The contract's types as Pydantic ones."""

    def __init__(self, definitions: Mapping[str, list[dict[str, Any]]]) -> None:
        self._definitions = definitions
        self._built: dict[str, type[BaseModel]] = {}

    def model(self, name: str, fields: list[dict[str, Any]]) -> type[BaseModel]:
        spec: dict[str, Any] = {field["name"]: self._field(field) for field in fields}
        return create_model(name, __config__=ConfigDict(extra="forbid"), **spec)

    def _field(self, field: dict[str, Any]) -> tuple[Any, Any]:
        kind = self._type(field["type"])
        if field.get("nullable"):
            kind = kind | None
        default = ... if field.get("required") else field.get("default", UNSET)
        return kind, Field(default, description=field.get("doc"), ge=field.get("min"))

    def _type(self, node: Any) -> Any:
        if isinstance(node, str):
            return _SCALARS[node]
        ((kind, value),) = node.items()
        if kind == "list":
            return list[self._type(value)]  # type: ignore[misc]
        if kind == "enum":
            return Literal[tuple(value)]
        if kind != "model":
            raise RuntimeError(f"the contract has an unknown type {kind!r}")
        if value not in self._built:
            self._built[value] = self.model(value, self._definitions[value])
        return self._built[value]


def _run(name: str, binding: Binding, /, **values: Any) -> Any:
    for check in BEFORE.get(name, ()):
        check(values)
    result = call(get_client(), binding, values)
    for change in AFTER.get(name, ()):
        result = change(result, values)
    return result


def _binding(row: dict[str, Any], models: Mapping[str, tuple[WireField, ...]]) -> Binding:
    inputs = tuple(Input(place=target.pop("in"), **target) for target in row["inputs"])
    return Binding(
        method=row["method"],
        path=row["path"],
        inputs=inputs,
        models=models,
        has_body="body" in row,
        is_text=row["response"] == "text",
        paged=row.get("paged", False),
        items=row.get("items"),
    )


def build(
    contract: dict[str, Any], bindings: dict[str, Any], groups: Mapping[str, Group]
) -> list[Operation]:
    if lost := (BEFORE.keys() | AFTER.keys()) - contract["operations"].keys():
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
            params=models.model(f"{name}Params", row["inputs"]),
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
