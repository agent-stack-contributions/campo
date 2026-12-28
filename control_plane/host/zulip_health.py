"""HTTP health probe helper for connected-host Zulip endpoints behind SSO."""

from __future__ import annotations

import datetime as dt
import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any, Never

from control_plane.common.constants import CheckResult
from control_plane.discussions.clients import extract_host_header
from control_plane.host.zulip_paperclip import doctor_paperclip_zulip

if TYPE_CHECKING:
    from control_plane.host.config import HostConfig
    from control_plane.host.zulip import ZulipConfig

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
    backend would mask that backend until a direct probe URL is configured.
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


def resolve_doctor_origin(zulip: ZulipConfig) -> tuple[str, bool]:
    """Keep direct checks strict even when the public and direct URLs match."""
    direct = zulip.internal_url or zulip.discussions.zulip_api_url
    return direct or zulip.url, bool(direct)


def zulip_server_health(
    url: str, *, timeout: float = 3.0, public_url: str | None = None
) -> tuple[bool, str]:
    """Probe Zulip `/api/v1/server_settings` without following SSO redirects."""
    # Keep errors from request setup, transport or redirect parsing local to Zulip.
    try:
        return _probe_server(url, timeout, public_url)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        return False, str(exc)


def _reject_nonfinite(token: str) -> Never:
    raise ValueError(f"Invalid JSON number: {token}")


def _probe_server(url: str, timeout: float, public_url: str | None) -> tuple[bool, str]:
    direct = public_url is not None
    host_header = (
        extract_host_header(public_url, url) if public_url is not None else None
    )
    headers = {"Host": host_header} if host_header else {}
    request = urllib.request.Request(url, headers=headers)  # noqa: S310 -- configured Zulip server
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(request, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="strict" if direct else "replace")
            if resp.status != 200:
                return False, f"HTTP {resp.status}"
            try:
                parsed = json.loads(
                    body, parse_constant=_reject_nonfinite if direct else None
                )
            except ValueError:
                return False, "HTTP 200 non-JSON response (possible SSO login page)"
            if not isinstance(parsed, dict):
                return False, "HTTP 200 unexpected JSON payload"
            if direct and parsed.get("result") != "success":
                return False, "HTTP 200 without Zulip success result"
            return True, f"HTTP 200 ({body[:60].strip() or 'ok'})"
    except urllib.error.HTTPError as exc:
        if (
            not direct
            and url.startswith("https://")
            and is_sso_gate(exc.code, exc.headers, probed_url=url)
        ):
            return (
                True,
                f"HTTP {exc.code} behind external SSO (set zulip.internal_url or zulip.discussions.zulip_api_url to probe directly)",
            )
        return False, f"HTTP {exc.code}"


# Two Zulip ~90s long-poll heartbeat windows, matching Paperclip's
# ZULIP_POLL_STALE_AFTER_MS = 180_000 in server/src/services/zulip/receiver.ts.
# Lowering below ~120s flags healthy quiet polls as stale; raising higher delays
# detection of wedged sockets. Re-run tests/test_wave1_paperclip_reliability.py
# before changing.
DEFAULT_MAX_POLL_AGE_SECONDS = 180
# Tolerate 1-2 transient queue expirations or network blips during reconnect
# without noisy false positives while still alerting on persistent poll outages.
MIN_POLL_FAILURE_ALERT_COUNT = 3


def evaluate_zulip_receiver_health(
    endpoint: dict[str, Any],
    *,
    max_poll_age_seconds: int = DEFAULT_MAX_POLL_AGE_SECONDS,
) -> tuple[bool, str]:
    """Check persisted Zulip event-poll liveness separately from lease renewal."""
    health = endpoint.get("receiverHealth")
    if not isinstance(health, dict):
        return True, ""
    if health.get("pollStale") is True:
        last_ok = health.get("lastPollOkAt") or "never"
        last_err = health.get("lastPollError")
        suffix = f" ({last_err})" if last_err else ""
        return False, f"event poll stale (lastPollOkAt={last_ok}){suffix}"
    failures = health.get("consecutiveFailures")
    last_err = health.get("lastPollError")
    last_ok_raw = health.get("lastPollOkAt")
    queue_reg_raw = health.get("queueRegisteredAt")
    candidate_times: list[dt.datetime] = []
    for raw in (last_ok_raw, queue_reg_raw if not failures else None):
        if isinstance(raw, str) and raw.strip():
            try:
                candidate_times.append(
                    dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(
                        dt.UTC
                    )
                )
            except ValueError:
                return False, f"event poll timestamp unreadable ({raw})"
    if candidate_times:
        newest = max(candidate_times)
        age_s = (dt.datetime.now(dt.UTC) - newest).total_seconds()
        if age_s > max_poll_age_seconds:
            return (
                False,
                f"event poll stale ({int(age_s)}s since lastPollOkAt)",
            )
    if (
        isinstance(failures, int)
        and failures >= MIN_POLL_FAILURE_ALERT_COUNT
        and last_err
    ):
        return False, f"event poll failing ({failures}x): {last_err}"
    return True, ""


def check_zulip_receiver_health(
    profile_id: str, label: str, status: str, endpoint: dict[str, Any]
) -> CheckResult | None:
    """Return a failing CheckResult when a Zulip endpoint receiver is stale."""
    poll_ok, poll_detail = evaluate_zulip_receiver_health(endpoint)
    if poll_ok:
        return None
    return CheckResult(
        f"zulip:{profile_id}",
        label,
        False,
        f"status={status}, {poll_detail}",
        "Restart Paperclip or inspect Zulip event queue connectivity.",
    )


def doctor_zulip_profiles(config: HostConfig) -> list[CheckResult]:
    """Check Zulip profile plugins and credential env files (or Paperclip endpoints)."""
    if config.zulip.ingress == "paperclip":
        return doctor_paperclip_zulip(config)
    checks: list[CheckResult] = []
    shared_plugin = Path.home() / ".hermes" / "plugins" / "platforms" / "zulip"
    for profile in config.hermes.profiles:
        if profile.zulip is None or not profile.zulip.enabled:
            continue
        if config.hermes.runtime == "host":
            profile_plugin = (
                config.state_dir
                / "hermes"
                / profile.id
                / "plugins"
                / "platforms"
                / "zulip"
            )
            plugin_ok = profile_plugin.is_dir() or shared_plugin.is_dir()
            checks.append(
                CheckResult(
                    f"zulip:{profile.id}",
                    f"plugin ({profile.zulip.email})",
                    plugin_ok,
                    "installed" if plugin_ok else f"missing ({profile_plugin})",
                    ""
                    if plugin_ok
                    else (
                        "Install niyazmft/zulip-hermes-integration into "
                        "plugins/platforms/zulip or switch to hermes.runtime: container."
                    ),
                )
            )
        if profile.env_file is not None:
            env_ok = profile.env_file.is_file()
            checks.append(
                CheckResult(
                    f"zulip:{profile.id}:env",
                    f"credentials ({profile.env_file.name})",
                    env_ok,
                    "present" if env_ok else f"missing ({profile.env_file})",
                    ""
                    if env_ok
                    else "Create the 0600 profile env_file holding ZULIP_API_KEY.",
                )
            )
    return checks
