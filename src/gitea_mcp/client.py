import functools
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

import httpx2
from mcp_plinth import APIClient, APIError

from .config import Settings

PAGE_SIZE = 50

# How many empty pages in a row end a list whose end Gitea does not tell.
_EMPTY_PAGES = 3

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


class GiteaClient(APIClient):
    def __init__(self, *, settings: Settings, transport: httpx2.BaseTransport | None = None):
        self.base_url = settings.gitea_url.rstrip("/")
        self.token = settings.gitea_token
        super().__init__(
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
        return self.parse(self.request("GET", "/version"), dict)

    def error(self, response: httpx2.Response, body: Any) -> APIError:
        if response.has_redirect_location:
            body = (
                f"nothing was done, Gitea {body}. A renamed or transferred "
                "repository, user or organization answers so: use its new name."
            )
        return super().error(response, body)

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
        if not r.content:
            raise self.error(r, "expected a page, got an empty answer")
        answer = self.parse(r)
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

    def paginate(self, path: str, params: Params | None = None, items: str | None = None) -> list[Any]:
        """The whole list, all its pages."""
        return self.read_all(path, params, items).items

    def get_text(self, path: str) -> str:
        return self.request("GET", path).text
