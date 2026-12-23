import logging
import time
from collections.abc import Mapping
from typing import Any

import httpx2
from mcp_plinth import APIError

from .config import Settings

_PAGE_SIZE = 50

_log = logging.getLogger("gitea_mcp.client")

Params = Mapping[str, Any] | list[tuple[str, Any]]


class ResponseTooLarge(ValueError):
    """A response body passed the size its caller allows; the rest was not read."""

    def __init__(self, method: str, path: str, max_bytes: int):
        super().__init__(f"Gitea API {method} {path}: the response passed {max_bytes} bytes")


class GiteaClient:
    def __init__(self, *, settings: Settings, transport: httpx2.BaseTransport | None = None):
        self.base_url = settings.gitea_url.rstrip("/")
        self.token = settings.gitea_token
        self._http = httpx2.Client(
            base_url=f"{self.base_url}/api/v1",
            headers={"Authorization": f"token {self.token}"},
            timeout=30.0,
            transport=transport,
        )

    def check(self) -> dict:
        """Verify the credential; returns what the version tool reports as `service`.

        Gitea serves /version anonymously but rejects an Authorization header it
        cannot resolve, so this catches a bad token without requiring a token
        scope the rest of the session may not need.
        """
        if not self.base_url or not self.token:
            raise ValueError("GITEA_URL and GITEA_TOKEN must be set")
        return self.get("/version")

    def request(self, method: str, path: str, *, stream: bool = False, **kwargs) -> httpx2.Response:
        """Send one request; with `stream` the body is left unread and the caller closes the response."""
        start = time.perf_counter()
        if stream:
            r = self._http.send(self._http.build_request(method, path, **kwargs), stream=True)
        else:
            r = self._http.request(method, path, **kwargs)
        duration_ms = int((time.perf_counter() - start) * 1000)
        status = r.status_code
        if status >= 500:
            level = logging.ERROR
        elif status >= 400:
            level = logging.WARNING
        else:
            level = logging.INFO
        _log.log(level, "%s %s %d %dms", method, path, status, duration_ms)
        if status >= 400:
            r.read()
            raise APIError(status, method, path, r.text)
        return r

    def paginate(self, path: str, params: Params | None = None, items: str | None = None) -> list:
        """Every page of a list; `items` names the field that holds the list, if there is one."""
        query = httpx2.QueryParams(params)
        if "limit" not in query:
            query = query.set("limit", _PAGE_SIZE)
        result: list = []
        page = 1
        while True:
            r = self.request("GET", path, params=query.set("page", page))
            batch = r.json()
            if items:
                batch = batch[items]
            if not batch:
                return result
            result += batch
            # A short page is not a sign of the end: the server caps `limit` by its own setting.
            if len(result) >= int(r.headers.get("x-total-count", len(result) + 1)):
                return result
            page += 1

    def _json(self, method: str, path: str, **kwargs):
        r = self.request(method, path, **kwargs)
        return r.json() if r.content else None

    def get(self, path: str, params: dict | None = None):
        return self._json("GET", path, params=params)

    def post(self, path: str, json=None, **kwargs):
        return self._json("POST", path, json=json, **kwargs)

    def put(self, path: str, json=None, **kwargs):
        return self._json("PUT", path, json=json, **kwargs)

    def patch(self, path: str, json=None, **kwargs):
        return self._json("PATCH", path, json=json, **kwargs)

    def delete(self, path: str, params: dict | None = None):
        return self._json("DELETE", path, params=params)

    def get_text(self, path: str, params: dict | None = None) -> str:
        return self.request("GET", path, params=params).text

    def get_bytes(self, path: str, params: dict | None = None) -> bytes:
        """Raw response body, for endpoints that produce binary (media files)."""
        return self.request("GET", path, params=params).content

    def get_bytes_capped(self, path: str, *, max_bytes: int) -> bytes:
        """Raw response body, read in chunks; ResponseTooLarge once it passes `max_bytes`."""
        r = self.request("GET", path, stream=True)
        chunks: list[bytes] = []
        size = 0
        try:
            for chunk in r.iter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise ResponseTooLarge("GET", path, max_bytes)
                chunks.append(chunk)
        finally:
            r.close()
        return b"".join(chunks)

    def download(self, path: str, params: dict | None = None) -> bytes:
        """GET a file the API serves via redirect, returning the bytes it lands on.

        Redirects are off everywhere else on purpose: httpx2 strips the
        Authorization header on a cross-origin hop, so a silently
        unauthenticated retry would look like an empty result. The endpoints
        that need this hand out a short-lived signed URL whose signature IS the
        credential, which is why dropping the header there is correct.
        """
        return self.request("GET", path, params=params, follow_redirects=True).content

    def post_text(self, path: str, content: str, content_type: str) -> str:
        """POST a raw (non-JSON) request body; used by the markdown/markup renderers."""
        return self.request(
            "POST", path, content=content.encode(), headers={"Content-Type": content_type}
        ).text

    def upload(self, path: str, field: str, filename: str, data: bytes, params: dict | None = None):
        """POST one `multipart/form-data` file part.

        Gitea's attachment endpoints take the file under a fixed field name
        (`attachment`) and read the display name from a query param, not from
        the part. httpx2 sets the multipart Content-Type and boundary itself.
        """
        return self._json("POST", path, files={field: (filename, data)}, params=params)
