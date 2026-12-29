"""Health checks and plan summary helpers for host-managed roundtables."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import TYPE_CHECKING, Any

from control_plane.common.constants import CheckResult
from control_plane.discussions.clients import extract_host_header
from control_plane.host.discussions.config import (
    discussions_runtime_path,
    resolve_moderator_target,
    resolve_zulip_api_url,
)
from control_plane.host.paperclip_tools import check_env_file_key

if TYPE_CHECKING:
    from control_plane.host.config import HostConfig

PROBE_TIMEOUT_SECONDS = 3.0


def _probe_http(url: str, *, host_header: str | None = None) -> tuple[bool, str]:
    headers = {"Host": host_header} if host_header else {}
    req = urllib.request.Request(url, headers=headers, method="GET")  # noqa: S310 -- configured loopback/internal URL
    try:
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT_SECONDS) as resp:  # noqa: S310 -- configured loopback/internal URL
            body = resp.read().decode("utf-8", errors="replace")
            if resp.status != 200:
                return False, f"HTTP {resp.status}"
            try:
                parsed = json.loads(body)
            except ValueError:
                return (
                    False,
                    "HTTP 200 non-JSON response (possible SSO login page)",
                )
            if not isinstance(parsed, dict) or parsed.get("result") != "success":
                return False, "HTTP 200 unexpected Zulip server_settings payload"
            return True, "HTTP 200 (Zulip API ok)"
    except (urllib.error.URLError, OSError) as exc:
        return False, str(exc)


def doctor_discussions(config: HostConfig) -> list[CheckResult]:
    """Verify roundtable runtime manifest, moderator env, and Zulip API access."""
    disc = config.zulip.discussions
    if not disc.enabled:
        return []
    checks: list[CheckResult] = []
    manifest = discussions_runtime_path(config)
    checks.append(
        CheckResult(
            "discussions",
            "runtime manifest",
            manifest.is_file(),
            "present" if manifest.is_file() else f"missing ({manifest})",
            ""
            if manifest.is_file()
            else "Run `campo host apply` to render runtime.json.",
        )
    )
    if disc.moderator_env_file is not None:
        ok, detail, fix = check_env_file_key(
            disc.moderator_env_file,
            "MODERATOR_API_KEY",
            fix_hint=(
                f"Create 0600 {disc.moderator_env_file} with MODERATOR_API_KEY=<key>."
            ),
        )
        checks.append(CheckResult("discussions", "moderator env file", ok, detail, fix))
    pc_env = disc.paperclip_env_file or config.delivery.env_file
    if pc_env is not None:
        for key in ("PAPERCLIP_OWNER_EMAIL", "PAPERCLIP_OWNER_PASSWORD"):
            ok, detail, fix = check_env_file_key(
                pc_env,
                key,
                fix_hint=f"Add {key}=... to 0600 {pc_env} for Paperclip cross-posting.",
            )
            checks.append(
                CheckResult("discussions", f"paperclip env ({key})", ok, detail, fix)
            )
    zulip_api = resolve_zulip_api_url(config)
    z_ok, z_detail = _probe_http(
        f"{zulip_api.rstrip('/')}/api/v1/server_settings",
        host_header=extract_host_header(config.zulip.url, zulip_api),
    )
    checks.append(
        CheckResult(
            "discussions",
            f"zulip api ({zulip_api})",
            z_ok,
            z_detail,
            ""
            if z_ok
            else "Set zulip.discussions.zulip_api_url to a direct Zulip origin.",
        )
    )
    return checks


def build_discussions_plan(config: HostConfig) -> dict[str, Any]:
    """Return a non-secret summary of roundtable settings for `campo host plan`."""
    disc = config.zulip.discussions
    if not disc.enabled:
        return {"enabled": False}
    target = resolve_moderator_target(config)
    return {
        "enabled": True,
        "moderator": target["backend_name"],
        "moderator_model": target["model"],
        "default_mode": disc.default_mode,
        "default_min_rounds": disc.default_min_rounds,
        "default_max_turns": disc.default_max_turns,
        "hard_max_turns": disc.hard_max_turns,
        "round_one_timeout_seconds": disc.round_one_timeout_seconds,
        "streams": list(disc.streams or config.zulip.streams),
    }
