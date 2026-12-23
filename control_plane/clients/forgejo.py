"""Forgejo API client and the one way to list a collection.

Forgejo clamps `limit` to its `MAX_RESPONSE_ITEMS`, 50 by default, and answers a
larger request with a full 50-item page. Ending the listing on a page shorter than
the requested `limit` would then drop data without an error. `paginate` ends only
on the server's own signal.
"""

import re
from typing import Any

from control_plane.clients.http import (
    ClientError,
    JsonClient,
    Response,
)
from control_plane.clients.http import (
    PageCapExceeded as PageCapExceeded,
)

API = "/api/v1"
DEFAULT_LIMIT = 50
MAX_LIMIT = 100
# Hard ceiling of 200 pages (10,000 items at Forgejo's default 50-item clamp): bounds
# runaway pagination loops while failing loudly instead of truncating. A repository
# with more than 10,000 pull requests or reviews will raise PageCapExceeded and block
# sync; test with a >10,000-item fixture before raising or lowering this cap.
DEFAULT_MAX_PAGES = 200
NEXT = re.compile(r'rel="?next"?')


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
    `Link: rel="next"` when the server sends `Link`, then an empty page.
    Issue timelines use page counts and end on an empty page. Reaching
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
        rows = _page(response, path)
        items += rows
        if _finished(response, len(items), path):
            return items
        if not rows:
            if _matches_review_timeline(client, path, items, limit, max_pages):
                return items
            total = response.headers["x-total-count"]
            raise RuntimeError(
                f"GET {path.split('?')[0]} ended at {len(items)} of {total} items."
            )
    raise PageCapExceeded(
        f"GET {path.split('?')[0]} needs more than {max_pages} pages."
    )


TIMELINE = re.compile(r"(?:/api/v1)?/repos/[^/]+/[^/]+/issues/[0-9]+/timeline")


def _page(response: Response, path: str) -> list[Any]:
    if response.status != 200:
        raise ClientError("GET", path, response.status)
    rows = response.data
    # Forgejo 15 counts just this page on timelines and returns null at the end.
    if TIMELINE.fullmatch(path):
        if rows is None:
            rows = []
        if not isinstance(rows, list) or response.headers.get("x-total-count") != str(
            len(rows)
        ):
            raise RuntimeError(f"GET {path} returned an inconsistent timeline count.")
    if not isinstance(rows, list):
        raise ClientError("GET", path, response.status)
    return rows


def _finished(response: Response, collected: int, path: str) -> bool:
    if TIMELINE.fullmatch(path):
        return not response.data
    total = response.headers.get("x-total-count", "")
    if total.isdigit():
        return collected >= int(total)
    if "link" in response.headers:
        return not NEXT.search(response.headers["link"]) or not response.data
    return not response.data


def _is_hidden_draft(client: JsonClient, path: str, review_id: object) -> bool:
    if not isinstance(review_id, int) or isinstance(review_id, bool) or review_id < 1:
        return False
    detail = client.request("GET", f"{path}/{review_id}")
    # Forgejo 15 leaks other users' PENDING drafts into issue timelines as
    # "review" events while returning 404 on single-review GET. Any 200
    # published review or non-404 error fails closed so a dropped review
    # (such as REQUEST_CHANGES) can never be silently ignored.
    if detail.status == 404:
        return True
    return (
        detail.status == 200
        and isinstance(detail.data, dict)
        and detail.data.get("state") == "PENDING"
    )


def _matches_review_timeline(
    client: JsonClient, path: str, items: list[Any], limit: int, max_pages: int
) -> bool:
    # Forgejo counts other users' drafts but hides them from the review list.
    # Check published reviews independently: a missing request for changes
    # must still block a merge. One review can produce several timeline events.
    match = re.fullmatch(
        r"((?:/api/v1)?/repos/[^/]+/[^/]+)/pulls/([0-9]+)/reviews", path
    )
    if not match:
        return False
    timeline = paginate(
        client,
        f"{match[1]}/issues/{match[2]}/timeline",
        limit=limit,
        max_pages=max_pages,
    )
    published = {event["review_id"] for event in timeline if event["type"] == "review"}
    # Two different shortfalls must not fail closed. A hidden draft is
    # another user's unpublished review: Forgejo counts it in
    # X-Total-Count but returns no row for it at all. A PENDING row that
    # does appear is one the caller may see (usually their own draft);
    # it is unpublished, so it is not a published review either. A
    # REQUEST_REVIEW row is likewise only a request marker with its own
    # id, recorded as a "review_request" event rather than a "review"
    # event, so it can never match `published`. Excluding the latter two
    # keeps a list shortened only by hidden drafts or open requests from
    # raising, while a genuinely missing published review still raises.
    visible = [
        row["id"] for row in items if row["state"] not in ("PENDING", "REQUEST_REVIEW")
    ]
    if len(visible) != len(set(visible)) or not set(visible) <= published:
        return False
    return all(
        _is_hidden_draft(client, path, review_id)
        for review_id in sorted(published - set(visible))
    )
