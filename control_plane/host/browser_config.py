"""Resolve connected-host browser access without importing sandbox code."""

import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from control_plane.common import browser_access as routes
from control_plane.common.constants import xdg_config_dir
from control_plane.common.yaml_io import mapping, read_yaml, write_private_once
from control_plane.host.discussions.config import render_discussions_assets
from control_plane.host.paperclip_tools import PaperclipConfig

ACCESS_HINT = "set paperclip.browser_access: false or provide a valid connections.yml access block"


def load_access() -> dict[str, Any] | None:
    """Read only the optional access block from the operator's connections file."""
    file = xdg_config_dir() / "connections.yml"
    try:
        raw = read_yaml(file)
    except FileNotFoundError:
        return None
    data = mapping(raw, {"access", "connections"}, "Campo host settings")
    if "access" not in data:
        return None
    return routes.browser_access(data["access"], file.parent)


def _origin(value: str) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return None
    return parsed.scheme, parsed.hostname.rstrip(".").casefold(), port


def _validate_name(name: str, access: dict[str, Any]) -> None:
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    for prefix in ("open-", "paperclip-"):
        candidate = prefix + name
        # DNS labels are capped at 63 ASCII bytes; longer labels break
        # resolver/Caddy parsing, so test boundary-length names before changing it.
        if len(candidate.encode("ascii")) > 63 or not re.fullmatch(label, candidate):
            raise ValueError(
                f"host name {name!r} makes an invalid DNS label with {prefix!r}; "
                "choose a shorter name without a trailing hyphen"
            )
        hostname = f"{candidate}.{access['domain']}"
        # Full DNS hostnames are capped at 253 ASCII bytes; longer names break
        # resolver/Caddy parsing, so test boundary-length domains before changing it.
        if len(hostname.encode("ascii")) > 253:
            raise ValueError(f"browser hostname {hostname!r} exceeds 253 characters")


def resolve(
    name: str,
    paperclip: PaperclipConfig,
    access: dict[str, Any] | None,
    *,
    public_url_explicit: bool = False,
) -> tuple[PaperclipConfig, dict[str, Any] | None]:
    """Derive the public URL once, retaining whether it was explicit."""
    if not paperclip.browser_access:
        return paperclip, None
    if access is None:
        raise ValueError(
            f"paperclip.browser_access is on but access is missing; {ACCESS_HINT}"
        )
    _validate_name(name, access)
    derived = routes.urls(name, access, routes.HOST_SERVICES)["paperclip"]
    if public_url_explicit:
        if _origin(paperclip.public_url) != _origin(derived):
            raise ValueError(
                "paperclip.public_url conflicts with the registered HTTPS origin "
                f"{derived}; remove the explicit value or make the origins match"
            )
    return replace(paperclip, public_url=derived), access


def resolve_host(
    name: str,
    paperclip: PaperclipConfig,
    should_resolve: bool,
    *,
    public_url_explicit: bool = False,
) -> tuple[PaperclipConfig, dict[str, Any] | None]:
    if not should_resolve:
        return paperclip, None
    try:
        # Validate a present access block even when publishing is disabled. A
        # valid block alone still has no effect, while malformed settings must
        # not authorize a route-removal apply.
        access = load_access()
    except (OSError, ValueError) as error:
        raise ValueError(
            f"Could not read browser access settings; {ACCESS_HINT}: {error}"
        ) from error
    if not paperclip.browser_access:
        return paperclip, None
    return resolve(name, paperclip, access, public_url_explicit=public_url_explicit)


def browser_environment(config: Any) -> dict[str, str]:
    """Return the public-URL environment needed by browser-enabled Paperclip."""
    if not config.paperclip.browser_access:
        return {}
    return {
        "PAPERCLIP_MANAGED_RUNTIME_PUBLIC_URL": config.paperclip.public_url,
        "BETTER_AUTH_TRUSTED_ORIGINS": f"http://127.0.0.1:{config.paperclip.port}",
    }


def previous_discussions_public_url(config: Any) -> tuple[bool, str | None]:
    # Render-only applies also rewrite runtime.json. Initialize a separate marker
    # from the old manifest on the first render; later renders must not consume
    # the pending URL change.
    applied = config.state_dir / "paperclip" / "applied_public_url"
    manifest = config.state_dir / "discussions" / "runtime.json"
    previous: str | None
    if applied.exists():
        try:
            previous = applied.read_text(encoding="utf-8").strip()
        except OSError:
            return True, None
        return True, previous or None
    if not manifest.exists():
        write_private_once(applied, config.paperclip.public_url + "\n")
        return False, None
    try:
        previous = json.loads(manifest.read_text(encoding="utf-8"))["paperclip"][
            "public_url"
        ]
    except (OSError, ValueError, KeyError, TypeError):
        previous = None
    if not isinstance(previous, str):
        previous = ""
    write_private_once(applied, previous + "\n")
    return True, previous or None


def update_paperclip_environment(server_service: dict[str, Any], config: Any) -> None:
    # Match the sandbox browser template: the public HTTPS URL is explicit,
    # while loopback remains trusted for CLI sign-in and callbacks.
    server_service["environment"].update(browser_environment(config))


def render_browser_discussions(
    config: Any, unit_dir: Path, repo_root: Path
) -> tuple[list[str], Path | None, dict[str, bool]]:
    """Render discussions while retaining the pre-render public-URL marker."""
    manifest_existed, previous_public_url = previous_discussions_public_url(config)
    discussions_units, discussions_runtime = render_discussions_assets(
        config, unit_dir, repo_root
    )
    return (
        discussions_units,
        discussions_runtime,
        {
            "paperclip_public_url_changed": (
                manifest_existed and previous_public_url != config.paperclip.public_url
            )
        },
    )
