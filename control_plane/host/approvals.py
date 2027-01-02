"""Optional Hermes command approval modes for connected-host profiles."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from control_plane.common.constants import CheckResult

if TYPE_CHECKING:
    from control_plane.host.config import HostConfig

APPROVAL_MODES = ("off", "smart", "manual")


def parse_approvals(data: Mapping[str, Any], label: str) -> str | None:
    """Validate an optional ``approvals`` mode (off, smart or manual)."""
    if "approvals" not in data:
        return None
    mode = data["approvals"]
    # YAML 1.1 loaders read unquoted `off` as boolean False.
    if mode is False:
        return "off"
    if not isinstance(mode, str) or mode not in APPROVAL_MODES:
        raise ValueError(f"{label}.approvals must be off, smart or manual")
    return mode


def approval_checks(config: HostConfig) -> list[CheckResult]:
    """Report each profile's command approval mode, warning on host `off`."""
    checks: list[CheckResult] = []
    for profile in config.hermes.profiles:
        mode = profile.approvals
        warning = mode == "off" and config.hermes.runtime == "host"
        detail = mode or "Hermes default"
        if warning:
            detail += (
                " on runtime: host; commands run as your user "
                "without a container boundary"
            )
        checks.append(
            CheckResult(
                f"hermes:{profile.id}", "approvals", True, detail, warning=warning
            )
        )
    return checks
