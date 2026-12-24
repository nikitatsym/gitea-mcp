import functools
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

import httpx2
from mcp_plinth import APIError, ToolError

from .config import Settings

PAGE_SIZE = 50

# How many empty pages in a row end a list whose end Gitea does not tell.
_EMPTY_PAGES = 3

_log = logging.getLogger("gitea_mcp.client")

Params = Mapping[str, Any] | list[tuple[str, Any]]

End = Literal["total", "counter", "link", "truncated", "unknown"]
"""What tells that a page is the last one.

total      the number of rows, in X-Total-Count or `total_count`
counter    the same, but Gitea keeps the number apart from the rows, and it can be off
link       the Link header
truncated  the field `truncated` of the answer
unknown    nothing
"""


@dataclass(frozen=True, slots=True)
class Page:
    items: list[Any]
    answer: Any
    last: bool
    """False also if the list may have ended, but Gitea does not tell."""


class ResponseTooLarge(Exception):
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
        try:
            if stream:
                r = self._http.send(self._http.build_request(method, path, **kwargs), stream=True)
            else:
                r = self._http.request(method, path, **kwargs)
        except httpx2.InvalidURL as exc:
            # __init__ has parsed the address of Gitea, so the fault is in what the caller has passed.
            raise ToolError(f"nothing was sent, the params do not make a valid URL: {exc}") from exc
        duration_ms = int((time.perf_counter() - start) * 1000)
        status = r.status_code
        if status >= 500:
            level = logging.ERROR
        elif status >= 300:
            level = logging.WARNING
        else:
            level = logging.INFO
        _log.log(level, "%s %s %d %dms", method, path, status, duration_ms)
        if status >= 400:
            r.read()
            raise APIError(status, method, path, r.text)
        if status >= 300:
            r.close()
            where = r.headers.get("location")
            raise APIError(
                status, method, path,
                f"nothing was done, Gitea redirects to {where}. A renamed or transferred "
                "repository, user or organization answers so: use its new name.",
            )
        return r

    def read_page(
        self,
        path: str,
        params: Params,
        items: str | None = None,
        end: End = "total",
        *,
        before: int = 0,
        **kwargs: Any,
    ) -> Page:
        """The page of a list that `params` ask for, in the field `items` if the list has one.

        `before` is the number of items on the pages before it, if the caller has them.
        """
        query = httpx2.QueryParams(params)
        r = self.request("GET", path, params=query, **kwargs)
        answer = r.json()
        found = (answer[items] if items else answer) or []
        return Page(found, answer, self._is_last(r, answer, query, len(found), before, end))

    def _is_last(
        self, r: httpx2.Response, answer: Any, query: httpx2.QueryParams, got: int, before: int, end: End
    ) -> bool:
        if end == "unknown":
            return False
        if end == "link":
            return 'rel="next"' not in r.headers.get("link", "")
        if end == "truncated":
            return not answer["truncated"]
        in_answer = answer.get("total_count") if isinstance(answer, dict) else None
        total = r.headers.get("x-total-count", in_answer)
        if total is None:
            return got == 0
        if end == "total" and before + got >= int(total):
            return True
        # Gitea drops the rows that the caller may not see after it has cut the page. So neither a
        # short page nor an empty one is the end; only the place of the page in the list tells.
        size = self._page_size(r, query, got)
        if size is None:
            return got == 0
        place = (max(int(query.get("page", 1)), 1) - 1) * size + got
        return place >= int(total) and (end == "total" or got < size)

    def _page_size(self, r: httpx2.Response, query: httpx2.QueryParams, got: int) -> int | None:
        """How many rows Gitea has put on a page; None if the endpoint takes no `limit`."""
        if "x-perpage" in r.headers:
            return int(r.headers["x-perpage"])
        if "limit" not in query:
            return None
        limit = int(query["limit"])
        if limit == got:
            return limit
        if limit < 1:
            return self._api_settings["default_paging_num"]
        return min(limit, self._api_settings["max_response_items"])

    @functools.cached_property
    def _api_settings(self) -> dict[str, int]:
        return self.get("/settings/api")

    def read_all(
        self,
        path: str,
        params: Params | None = None,
        items: str | None = None,
        end: End = "total",
        **kwargs: Any,
    ) -> Page:
        """All pages as one, with the answer of the last of them."""
        query = httpx2.QueryParams(params).set("limit", PAGE_SIZE)
        result: list[Any] = []
        number = empty = 0
        while True:
            number += 1
            page = self.read_page(
                path, query.set("page", number), items, end, before=len(result), **kwargs
            )
            result += page.items
            empty = 0 if page.items else empty + 1
            if page.last or (end == "unknown" and empty == _EMPTY_PAGES):
                return Page(result, page.answer, page.last)

    def paginate(
        self, path: str, params: Params | None = None, items: str | None = None, **kwargs: Any
    ) -> list[Any]:
        """The whole list, all its pages."""
        return self.read_all(path, params, items, **kwargs).items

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

    def get_text(self, path: str, params: dict | None = None, **kwargs) -> str:
        return self.request("GET", path, params=params, **kwargs).text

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
        """GET a file that the API may serve via redirect, returning the bytes it lands on.

        Other redirects are errors: httpx2 strips the Authorization header on a
        cross-origin hop, and a renamed repository redirects writes too. The
        endpoints that need this hand out a short-lived signed URL whose
        signature IS the credential, which is why dropping the header there is
        correct.
        """
        return self.request("GET", path, params=params, follow_redirects=True).content

    def upload(self, path: str, field: str, filename: str, data: bytes, params: dict | None = None):
        """POST one `multipart/form-data` file part.

        Gitea's attachment endpoints take the file under a fixed field name
        (`attachment`) and read the display name from a query param, not from
        the part. httpx2 sets the multipart Content-Type and boundary itself.
        """
        return self._json("POST", path, files={field: (filename, data)}, params=params)
