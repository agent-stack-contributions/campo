"""HTTP health probe helper for connected-host Zulip endpoints behind SSO."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

_SSO_REDIRECT_MARKERS = (
    "cloudflareaccess.com",
    "/cdn-cgi/access/login",
    "accounts.google.com",
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Stop redirects so 30x SSO login responses surface status and `Location`."""

    def redirect_request(  # noqa: PLR0913 -- HTTPRedirectHandler signature  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


def is_sso_gate(status: int, headers: Any) -> bool:
    """Return True when an HTTPS endpoint responds with an external SSO gate.

    Matches Cloudflare Access (`cf-access-domain`, `www-authenticate` containing
    `cloudflareaccess`) and redirects to Cloudflare Access or Google Sign-In on
    `301`/`302`/`303`/`307`/`308`/`401`/`403`. Deliberately excludes generic WAF
    headers such as `cf-mitigated` so firewall blocks and outages still fail
    `campo host doctor`. A misconfigured SSO policy returning 403/302 on a broken
    backend would mask that backend until `zulip.internal_url` is configured to
    probe Zulip directly.
    """
    if headers is None:
        return False
    lower = {str(k).lower(): str(v).lower() for k, v in headers.items()}
    if status in (401, 403) and (
        "cf-access-domain" in lower
        or "cloudflareaccess" in lower.get("www-authenticate", "")
    ):
        return True
    location = lower.get("location", "")
    return status in (301, 302, 303, 307, 308, 401, 403) and any(
        marker in location for marker in _SSO_REDIRECT_MARKERS
    )


def zulip_server_health(url: str, *, timeout: float = 3.0) -> tuple[bool, str]:
    """Probe Zulip `/api/v1/server_settings` without following SSO redirects."""
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(url, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            if resp.status != 200:
                return False, f"HTTP {resp.status}"
            try:
                parsed = json.loads(body)
            except ValueError:
                return False, "HTTP 200 non-JSON response (possible SSO login page)"
            if not isinstance(parsed, dict):
                return False, "HTTP 200 unexpected JSON payload"
            return True, f"HTTP 200 ({body[:60].strip() or 'ok'})"
    except urllib.error.HTTPError as exc:
        if url.startswith("https://") and is_sso_gate(exc.code, exc.headers):
            return (
                True,
                f"HTTP {exc.code} behind external SSO (set zulip.internal_url to probe directly)",
            )
        return False, f"HTTP {exc.code}"
    except (urllib.error.URLError, OSError) as exc:
        return False, str(exc)
