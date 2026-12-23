"""Turn the validated inputs of any generated operation into its request, by the binding alone."""

import base64
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

from pydantic import BaseModel
from pydantic_core import to_jsonable_python

from .client import GiteaClient


@dataclass(frozen=True, slots=True)
class Field:
    """Where a field of a nested object goes."""

    name: str
    wire: str
    encoding: Literal["base64"] | None = None


@dataclass(frozen=True, slots=True)
class Input:
    """Where an input goes; one without a name always sends `fixed`."""

    place: Literal["path", "query", "body"]
    wire: str
    name: str | None = None
    fixed: Any = None
    encoding: Literal["base64"] | None = None


@dataclass(frozen=True, slots=True)
class Binding:
    method: str
    path: str
    inputs: tuple[Input, ...]
    models: Mapping[str, tuple[Field, ...]]
    has_body: bool
    is_text: bool
    paged: bool
    items: str | None


def call(client: GiteaClient, binding: Binding, values: dict[str, Any]) -> Any:
    """Send the request; an input that is not in `values` is not sent."""
    path = binding.path
    query: list[tuple[str, str]] = []
    body: dict[str, Any] = {}
    for target in binding.inputs:
        if target.name is None:
            value = target.fixed
        elif target.name in values:
            value = _plain(values[target.name], target.encoding, binding.models)
        else:
            continue
        if target.place == "body":
            body[target.wire] = value
        elif target.place == "query":
            query += [(target.wire, text) for text in _query_texts(target.wire, value)]
        else:
            path = path.replace(f"{{{target.wire}}}", _segment(target.wire, value))
    if binding.paged and "page" not in values:
        return client.paginate(path, query, binding.items)
    json = body if binding.has_body else None
    response = client.request(binding.method, path, params=query, json=json)
    if binding.is_text:
        return _text(path, response.content)
    if not response.content:
        return None
    return response.json()[binding.items] if binding.items else response.json()


def _text(path: str, content: bytes) -> str:
    try:
        return content.decode()
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path} is not UTF-8 text: {exc}") from exc


def _plain(
    value: Any, encoding: str | None, models: Mapping[str, tuple[Field, ...]]
) -> Any:
    """`value` as JSON data, without the fields that the caller omitted."""
    if isinstance(value, BaseModel):
        return {
            field.wire: _plain(getattr(value, field.name), field.encoding, models)
            for field in models[type(value).__name__]
            if field.name in value.model_fields_set
        }
    if isinstance(value, list):
        return [_plain(item, encoding, models) for item in value]
    if encoding == "base64" and value is not None:
        return base64.b64encode(value.encode()).decode()
    return to_jsonable_python(value)


def _query_texts(wire: str, value: Any) -> list[str]:
    if isinstance(value, list):
        if not value:
            raise ValueError(f"{wire}: an empty list cannot be sent; omit it to not filter by it")
        return [text for item in value for text in _query_texts(wire, item)]
    return [str(value).lower() if isinstance(value, bool) else str(value)]


def _segment(wire: str, value: Any) -> str:
    # Empty and dot segments would lead to another endpoint, maybe one of another group.
    if value in ("", ".", ".."):
        raise ValueError(f"{wire}: {value!r} does not name anything")
    return quote(str(value), safe="")
