"""Forgejo API client and the one way to list a collection.

Forgejo clamps `limit` to its `MAX_RESPONSE_ITEMS`, 50 by default, and answers a
larger request with a full 50-item page. Ending the listing on a page shorter than
the requested `limit` would then drop data without an error. `paginate` ends only
on the server's own signal.
"""

import re
from typing import Any

from control_plane.clients.http import ClientError, JsonClient, Response

API = "/api/v1"
DEFAULT_LIMIT = 50
MAX_LIMIT = 100
# Hard ceiling of 200 pages (10,000 items at Forgejo's default 50-item clamp): bounds
# runaway pagination loops while failing loudly instead of truncating. A repository
# with more than 10,000 pull requests or reviews will raise PageCapExceeded and block
# sync; test with a >10,000-item fixture before raising or lowering this cap.
DEFAULT_MAX_PAGES = 200
NEXT = re.compile(r'rel="?next"?')


class PageCapExceeded(RuntimeError):
    """The listing needed more pages than `max_pages`. Nothing is returned."""


class ForgejoClient(JsonClient):
    """A JsonClient for one Forgejo origin that signs requests with a token.

    Paths are relative to `/api/v1`, as in the Forgejo API reference.
    """

    def __init__(self, origin: str, token: str, **options: Any) -> None:
        super().__init__(origin, auth_header="token " + token, **options)

    def request(self, method: str, path: str, body: Any = None) -> Response:
        return super().request(method, API + path, body)


def paginate(
    client: JsonClient,
    path: str,
    *,
    limit: int = DEFAULT_LIMIT,
    max_pages: int = DEFAULT_MAX_PAGES,
) -> list[Any]:
    """Return every item of a Forgejo list endpoint.

    The end of the data comes from, in order: `X-Total-Count`, then the absence of a
    `Link: rel="next"` when the server sends `Link`, then an empty page. Reaching
    `max_pages` first raises PageCapExceeded instead of returning a partial list.
    """
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}.")
    if max_pages < 1:
        raise ValueError("max_pages must be at least 1.")
    if re.search(r"[?&](page|limit)=", path):
        raise ValueError("paginate sets page and limit itself.")
    joiner = "&" if "?" in path else "?"
    items: list[Any] = []
    for page in range(1, max_pages + 1):
        response = client.request("GET", f"{path}{joiner}page={page}&limit={limit}")
        if response.status != 200 or not isinstance(response.data, list):
            raise ClientError("GET", path, response.status)
        items += response.data
        if _finished(response, len(items), path):
            return items
    raise PageCapExceeded(
        f"GET {path.split('?')[0]} needs more than {max_pages} pages."
    )


def _finished(response: Response, collected: int, path: str) -> bool:
    total = response.headers.get("x-total-count", "")
    if total.isdigit():
        if collected >= int(total):
            return True
        if not response.data:
            raise RuntimeError(
                f"GET {path.split('?')[0]} ended at {collected} of {total} items."
            )
        return False
    if "link" in response.headers:
        return not NEXT.search(response.headers["link"]) or not response.data
    return not response.data
