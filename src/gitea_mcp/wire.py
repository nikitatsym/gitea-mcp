"""Turn the validated inputs of any generated operation into its request, by the binding alone."""

import base64
import json
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from email.message import Message
from email.utils import collapse_rfc2231_value
from typing import Any, Literal
from urllib.parse import quote

import httpx2
from mcp_plinth import APIError, InputFile, ToolError
from pydantic import BaseModel
from pydantic_core import to_jsonable_python

from .client import End, GiteaClient
from .core import server

# Gitea answers only when it has stored the whole file or packed the whole archive. A gateway drops a
# call after 10 minutes.
_FILE_TIMEOUT = httpx2.Timeout(30.0, read=540.0)


@dataclass(frozen=True, slots=True)
class Field:
    """Where a field of a nested object goes."""

    name: str
    wire: str
    encoding: Literal["base64"] | None = None


@dataclass(frozen=True, slots=True)
class Input:
    """Where an input goes; one without a name always sends `fixed`."""

    place: Literal["path", "query", "body", "form"]
    wire: str
    name: str | None = None
    fixed: Any = None
    encoding: Literal["base64"] | None = None
    key: str | None = None
    """The field of the JSON object that the query input `wire` carries as text."""


@dataclass(frozen=True, slots=True)
class Binding:
    method: str
    path: str
    inputs: tuple[Input, ...]
    models: Mapping[str, tuple[Field, ...]]
    body: Literal["json", "text", "form"] | None
    response: Literal["json", "list", "text", "either", "file", "bytes"]
    """`list` is JSON too, but Gitea may answer null for an empty one. `bytes` are for a hook."""
    pages: Literal["all", "one"] | None
    """How a list in pages is served without `page`: the whole of it, or its first page."""
    items: str | None
    """The field of the answer that holds the list, if the answer is not the list itself."""
    fields: bool
    """Whether the other fields of the answer are for the caller too."""
    end: End
    redirects: bool
    max_bytes: int | None
    """The size over which an answer in bytes is refused."""
    too_large: str
    """What to do then."""


@dataclass(frozen=True, slots=True)
class Answer:
    data: Any
    last: bool | None = None
    """For one page of a list, whether it is the last one."""


def call(
    client: GiteaClient, binding: Binding, values: dict[str, Any], login: tuple[str, str] | None = None
) -> Answer:
    """Send the request; an input that is not in `values` is not sent.

    `login` is a user and a password to send instead of the token.
    """
    path = binding.path
    query: list[tuple[str, str]] = []
    texts: dict[str, dict[str, Any]] = {}
    body: dict[str, Any] = {}
    for target in binding.inputs:
        if target.key:
            texts.setdefault(target.wire, {})
        if target.name is None:
            value = target.fixed
        elif target.name in values:
            value = _plain(values[target.name], target.encoding, binding.models)
        else:
            if target.place == "path":
                path = path.replace(f"/{{{target.wire}}}", "")
            continue
        if target.place in ("body", "form"):
            body[target.wire] = value
        elif target.key:
            texts[target.wire][target.key] = value
        elif target.place == "query":
            query += [(target.wire, text) for text in _query_texts(target.wire, value)]
        else:
            path = path.replace(f"{{{target.wire}}}", segment(target.wire, value))
    query += [(wire, json.dumps(fields)) for wire, fields in texts.items()]
    auth: dict[str, Any] = {"auth": login} if login else {}
    if binding.pages:
        whole = binding.pages == "all" and "page" not in values
        read = client.read_all if whole else client.read_page
        page = read(path, query, binding.items, binding.end, **auth)
        data = page.answer | {binding.items: page.items} if binding.fields else page.items
        return Answer(data, None if whole else page.last)
    return Answer(_send(client, binding, path, query, body, auth))


def _send(
    client: GiteaClient,
    binding: Binding,
    path: str,
    query: list[tuple[str, str]],
    body: dict[str, Any],
    auth: dict[str, Any],
) -> Any:
    request: dict[str, Any] = {"params": query, "follow_redirects": binding.redirects} | auth
    if binding.body == "text":
        (text,) = body.values()
        request |= {"content": text.encode(), "headers": {"Content-Type": "text/plain"}}
    elif binding.body == "form":
        request |= {"files": body, "timeout": _FILE_TIMEOUT}
    elif binding.body == "json":
        request["json"] = body
    kind = binding.response
    if kind == "file":
        return save_file(client, binding.method, path, **request)
    if kind == "bytes":
        return _read(client, binding, path, **request)
    response = client.request(binding.method, path, **request)
    if kind == "either":
        content_type = response.headers.get("content-type", "")
        kind = "json" if content_type.startswith("application/json") else "text"
    if kind == "text":
        return _text(path, response.content)
    if not response.content:
        return None
    data = response.json()
    return [] if data is None and kind == "list" else data


def _read(client: GiteaClient, binding: Binding, path: str, **request: Any) -> bytes:
    """The answer as it is; what is over the limit is not read."""
    content = bytearray()
    with closing(client.request(binding.method, path, stream=True, **request)) as response:
        for chunk in response.iter_bytes():
            content += chunk
            if binding.max_bytes is not None and len(content) > binding.max_bytes:
                raise ToolError(f"{path}: the answer has more than {binding.max_bytes} bytes; {binding.too_large}")
    return bytes(content)


def save_file(client: GiteaClient, method: str, path: str, **request: Any) -> dict[str, Any]:
    """Give the caller the file that Gitea answers with, without holding it in memory."""
    request |= {"stream": True, "timeout": _FILE_TIMEOUT}
    with closing(client.request(method, path, **request)) as response:
        return server.save_file(_file_name(method, path, response), response.iter_bytes())


def _file_name(method: str, path: str, response: httpx2.Response) -> str:
    header = Message()
    header["Content-Disposition"] = response.headers.get("content-disposition", "")
    names = [value for key, value in header.get_params([], "Content-Disposition") if key == "filename"]
    if not names:
        # Gitea and its storage name every file. What has no name is a page, such as that of a sign-in.
        kind = response.headers.get("content-type")
        raise APIError(
            response.status_code, method, path, f"{response.url.host} has answered with {kind}, not with a file"
        )
    # A name beyond ASCII comes twice, whole in the last place.
    return collapse_rfc2231_value(names[-1])


def _text(path: str, content: bytes) -> str:
    try:
        return content.decode()
    except UnicodeDecodeError as exc:
        raise ToolError(f"{path} is not UTF-8 text: {exc}") from exc


def _plain(
    value: Any, encoding: str | None, models: Mapping[str, tuple[Field, ...]]
) -> Any:
    """`value` as JSON data, without the fields that the caller omitted; a file for a form stays open."""
    if isinstance(value, InputFile):
        return base64.b64encode(value.file.read()).decode() if encoding else (value.name, value.file)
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
