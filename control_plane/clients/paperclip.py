"""Paperclip API client and session helpers built on `JsonClient`.

Paperclip lists aren't paged the way Forgejo's are, so this has no `paginate`.
"""

import os
from collections.abc import Callable
from typing import Any

from control_plane.clients.http import JsonClient

Call = Callable[..., Any]


class PaperclipClient(JsonClient):
    """Bearer-authenticated Paperclip JSON client."""

    def __init__(self, origin: str, token: str, **options: Any) -> None:
        super().__init__(origin, auth_header="Bearer " + token, **options)


def paperclip_owner(
    origin: str, email: str, password: str, *, timeout: float = 15
) -> Call:
    """Return a Paperclip caller signed in with the board-owner cookie session.

    Paperclip requires an active heartbeat run ID (`X-Paperclip-Run-Id`) for
    agent API keys writing across issues. Host and sandbox systemd timers run
    outside a heartbeat run, so they authenticate with the board-owner session
    instead.
    """
    base = origin.rstrip("/")
    client = JsonClient(
        base,
        headers={"Origin": base},
        timeout=timeout,
        cookies=True,
    )
    client.call("/api/auth/sign-in/email", {"email": email, "password": password})
    return client.call


def paperclip_from_env(*, timeout: float = 15) -> Call:
    """Build a Paperclip caller from environment credentials."""
    origin = os.environ["PAPERCLIP_API_URL"]
    email = os.environ.get("PAPERCLIP_OWNER_EMAIL", "").strip()
    password = os.environ.get("PAPERCLIP_OWNER_PASSWORD", "").strip()
    if email and password:
        return paperclip_owner(origin, email, password, timeout=timeout)
    run_id = os.environ.get("PAPERCLIP_RUN_ID", "").strip()
    headers = {"X-Paperclip-Run-Id": run_id} if run_id else None
    client = PaperclipClient(
        origin, os.environ["PAPERCLIP_API_KEY"], headers=headers, timeout=timeout
    )
    return client.call
