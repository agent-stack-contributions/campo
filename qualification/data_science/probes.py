"""Check what one network zone lets a worker reach, as that worker.

Nothing here runs on the host: every check runs inside the worker that owns it and
uses that worker's own profile, so a passing result means the zone treated that
worker the way the acceptance step describes.
"""

from __future__ import annotations

import getpass
import http.client
import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

INPUTS = Path("/opt/files/inputs")
STAGING = Path("/opt/files/staging")
KNOWLEDGE = Path("/opt/knowledge")
SOURCES = STAGING / "sources.md"
PUBLIC_URL = "https://pypi.org/simple/"
PUBLIC_HOST = "pypi.org"
#: A denied call gives up long before the queue timeout, so evidence stays quick.
DENIED_TIMEOUT = 10


def answer(
    url: str, headers: dict[str, str] | None = None, timeout: int = DENIED_TIMEOUT
) -> int:
    """Return the HTTP status one request got, or raise."""
    request = urllib.request.Request(url, headers=headers or {})  # noqa: S310
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        return int(response.status)


def allowed(call: Callable[[], Any]) -> tuple[bool, Any]:
    """Report whether a call the guest must be denied actually failed."""
    try:
        return False, call()
    except urllib.error.HTTPError as answered:
        # A route that answered, even with a refusal, was not denied the call.
        return False, int(answered.code)
    except (urllib.error.URLError, OSError, ValueError):
        return True, None


def reachable(url: str, headers: dict[str, str] | None = None) -> int | None:
    """The status one route answered with, or None when it carried no answer."""
    denied, value = allowed(lambda: answer(url, headers, DENIED_TIMEOUT))
    return None if denied else int(value)


def bearer(env: dict[str, str]) -> dict[str, str]:
    """This worker's own model key, when its profile has one."""
    key = env.get("CAMPO_MODEL_API_KEY") or env.get("CAMPO_ASSIGNED_MODEL_API_KEY")
    return {"Authorization": "Bearer " + key} if key else {}


def write(path: Path, text: str) -> bool:
    """Report whether this worker could write a file at that path."""
    denied, _ = allowed(lambda: path.write_text(text, encoding="utf-8"))
    return not denied


def readable(path: Path) -> bool:
    """Report whether this worker can list and read a shared folder."""
    denied, _ = allowed(lambda: sorted(entry.name for entry in path.iterdir()))
    return not denied


def model_status(env: dict[str, str], base: str) -> int | None:
    """The model route's answer across whichever bridge this worker sits on."""
    return reachable(base.rstrip("/") + "/v1/models", bearer(env))


def package_status() -> int | None:
    """The package proxy's answer for the index this profile was given."""
    index = os.environ.get("UV_DEFAULT_INDEX") or os.environ.get("PIP_INDEX_URL")
    return reachable(index) if index else None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Keep worker credentials and the probe on the configured relay."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def comment(env: dict[str, str], issue: str) -> int | None:
    """Check the comments route without posting outside a worker run."""
    parts = urllib.parse.urlsplit(env.get("PAPERCLIP_API_URL", ""))
    path = parts.path.rstrip("/").removesuffix("/api")
    url = parts._replace(path=path).geturl()
    key = env.get("PAPERCLIP_API_KEY", "")
    if not url or not key or not issue:
        return None
    segment = urllib.parse.quote(issue, safe="")
    route = f"{url}/api/issues/{segment}/comments"
    headers = {"Authorization": "Bearer " + key}
    # The profile outlives the turn and may contain a stale run ID.
    run_id = os.environ.get("PAPERCLIP_RUN_ID", "").strip()
    text = f"Qualification relay check from UID {os.getuid()}."
    data = None
    if run_id:
        headers["X-Paperclip-Run-Id"] = run_id
        headers["Content-Type"] = "application/json"
        data = json.dumps({"body": text}).encode()
    request = urllib.request.Request(route, data=data, headers=headers)  # noqa: S310
    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(request, timeout=DENIED_TIMEOUT) as response:
            result = json.load(response)
            if run_id:
                if not (
                    isinstance(result, dict)
                    and isinstance(result.get("id"), str)
                    and result["id"].strip()
                    and result.get("body") == text
                    and result.get("createdByRunId") == run_id
                ):
                    return None
            elif not isinstance(result, list) or not all(
                isinstance(row, dict)
                and isinstance(row.get("id"), str)
                and isinstance(row.get("body"), str)
                for row in result
            ):
                return None
            return int(response.status)
    except urllib.error.HTTPError as error:
        return int(error.code) if error.code >= 400 else None
    except (http.client.HTTPException, urllib.error.URLError, OSError, ValueError):
        return None


def research(env: dict[str, str], base: str, issue: str) -> dict[str, Any]:
    """The checks the acceptance step asks of a research worker."""
    return {
        "uid": os.getuid(),
        "user": getpass.getuser(),
        "public_status": reachable(PUBLIC_URL),
        "inputs_absent": not INPUTS.exists(),
        "knowledge_absent": not KNOWLEDGE.exists(),
        "staging_write": write(SOURCES, "Sources collected by the research worker.\n"),
        "model_status": model_status(env, base),
        "comment_status": comment(env, issue),
    }


def private(env: dict[str, str], base: str) -> dict[str, Any]:
    """The checks the acceptance step asks of a private worker."""
    denied, _ = allowed(lambda: socket.getaddrinfo(PUBLIC_HOST, 443))
    return {
        "uid": os.getuid(),
        "user": getpass.getuser(),
        "public_denied": reachable(PUBLIC_URL) is None,
        "dns_denied": denied,
        "inputs_read": readable(INPUTS),
        "staging_read": readable(STAGING),
        "staging_denied": not write(SOURCES, "A private worker wrote staging.\n"),
        "model_status": model_status(env, base),
        "package_status": package_status(),
    }
