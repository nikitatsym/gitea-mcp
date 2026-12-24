"""Turn the validated inputs of any generated operation into its request, by the binding alone."""

import base64
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

from mcp_plinth import ToolError
from pydantic import BaseModel
from pydantic_core import to_jsonable_python

from .client import End, GiteaClient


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
    body: Literal["json", "text"] | None
    response: Literal["json", "list", "text", "either"]
    """`list` is JSON too, but Gitea may answer null for an empty one."""
    pages: Literal["all", "one"] | None
    """How a list in pages is served without `page`: the whole of it, or its first page."""
    items: str | None
    """The field of the answer that holds the list, if the answer is not the list itself."""
    fields: bool
    """Whether the other fields of the answer are for the caller too."""
    end: End
    redirects: bool


@dataclass(frozen=True, slots=True)
class Answer:
    data: Any
    last: bool | None = None
    """For one page of a list, whether it is the last one."""


def call(client: GiteaClient, binding: Binding, values: dict[str, Any]) -> Answer:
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
            if target.place == "path":
                path = path.replace(f"/{{{target.wire}}}", "")
            continue
        if target.place == "body":
            body[target.wire] = value
        elif target.place == "query":
            query += [(target.wire, text) for text in _query_texts(target.wire, value)]
        else:
            path = path.replace(f"{{{target.wire}}}", segment(target.wire, value))
    if binding.pages:
        whole = binding.pages == "all" and "page" not in values
        read = client.read_all if whole else client.read_page
        page = read(path, query, binding.items, binding.end)
        data = page.answer | {binding.items: page.items} if binding.fields else page.items
        return Answer(data, None if whole else page.last)
    return Answer(_send(client, binding, path, query, body))


def _send(
    client: GiteaClient,
    binding: Binding,
    path: str,
    query: list[tuple[str, str]],
    body: dict[str, Any],
) -> Any:
    if binding.body == "text":
        (text,) = body.values()
        headers = {"Content-Type": "text/plain"}
        response = client.request(
            binding.method, path, params=query, content=text.encode(), headers=headers
        )
    else:
        json = body if binding.body else None
        response = client.request(
            binding.method, path, params=query, json=json, follow_redirects=binding.redirects
        )
    kind = binding.response
    if kind == "either":
        content_type = response.headers.get("content-type", "")
        kind = "json" if content_type.startswith("application/json") else "text"
    if kind == "text":
        return _text(path, response.content)
    if not response.content:
        return None
    data = response.json()
    return [] if data is None and kind == "list" else data


def _text(path: str, content: bytes) -> str:
    try:
        return content.decode()
    except UnicodeDecodeError as exc:
        raise ToolError(f"{path} is not UTF-8 text: {exc}") from exc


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
            raise ToolError(f"{wire}: an empty list cannot be sent; omit it to not filter by it")
        return [text for item in value for text in _query_texts(wire, item)]
    return [str(value).lower() if isinstance(value, bool) else str(value)]


def segment(wire: str, value: Any) -> str:
    """`value` as one segment of a path."""
    # Empty and dot segments would lead to another endpoint, maybe one of another group.
    if value in ("", ".", ".."):
        raise ToolError(f"{wire}: {value!r} does not name anything")
    return quote(str(value), safe="")
