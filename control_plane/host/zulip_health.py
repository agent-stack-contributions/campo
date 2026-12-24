"""HTTP health probe helper for connected-host Zulip endpoints behind SSO."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_SSO_ALLOWED_HOSTS = ("cloudflareaccess.com", "accounts.google.com")
_CF_ACCESS_LOGIN_PATH = "/cdn-cgi/access/login"


def _header_values(headers: Any, name: str) -> list[str]:
    """Return every lowercased value for `name`, preserving repeated headers."""
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        raw = get_all(name) or []
        return [str(v).lower() for v in raw]
    target = name.lower()
    return [str(v).lower() for k, v in headers.items() if str(k).lower() == target]


def _is_sso_location(location: str, probed_origin: str = "") -> bool:
    """Return True for relative Access login paths or HTTPS SSO/probed hosts."""
    parsed = urllib.parse.urlparse(location.strip())
    if parsed.scheme == "" and parsed.netloc == "":
        return parsed.path.startswith(_CF_ACCESS_LOGIN_PATH)
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower()
    if any(
        host == domain or host.endswith(f".{domain}") for domain in _SSO_ALLOWED_HOSTS
    ):
        return True
    if parsed.path.startswith(_CF_ACCESS_LOGIN_PATH) and probed_origin:
        origin = urllib.parse.urlparse(probed_origin)
        origin_host = (origin.hostname or "").lower()
        origin_port = origin.port or (443 if origin.scheme == "https" else None)
        target_port = parsed.port or 443
        return (
            origin.scheme == "https"
            and host == origin_host
            and target_port == origin_port
        )
    return False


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


def is_sso_gate(status: int, headers: Any, *, probed_url: str = "") -> bool:
    """Return True when an HTTPS endpoint responds with an external SSO gate.

    Matches Cloudflare Access (`cf-access-domain`, `www-authenticate` containing
    `cloudflareaccess`) and redirects to Cloudflare Access or Google Sign-In
    (or `/cdn-cgi/access/login` relative or on the probed HTTPS origin) on
    `301`/`302`/`303`/`307`/`308`/`401`/`403`. Deliberately excludes generic WAF
    headers such as `cf-mitigated` so firewall blocks and outages still fail
    `campo host doctor`. A misconfigured SSO policy returning 403/302 on a broken
    backend would mask that backend until `zulip.internal_url` is configured to
    probe Zulip directly.
    """
    if headers is None:
        return False
    if status in (401, 403):
        if any(v.strip() for v in _header_values(headers, "cf-access-domain")):
            return True
        if any(
            "cloudflareaccess" in v for v in _header_values(headers, "www-authenticate")
        ):
            return True
    if status not in (301, 302, 303, 307, 308, 401, 403):
        return False
    return any(
        _is_sso_location(loc, probed_url) for loc in _header_values(headers, "location")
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
        if url.startswith("https://") and is_sso_gate(
            exc.code, exc.headers, probed_url=url
        ):
            return (
                True,
                f"HTTP {exc.code} behind external SSO (set zulip.internal_url to probe directly)",
            )
        return False, f"HTTP {exc.code}"
    except (urllib.error.URLError, OSError) as exc:
        return False, str(exc)
