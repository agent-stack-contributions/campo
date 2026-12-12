"""The operator's `delivery:` block: its fields, validation and defaults.

Split out of `delivery.py` so the module that stages and runs the reconciler
stays under the pylint module-length gate. Parsing here reads only the routing
configuration and the settings loader, never the staging half.
"""

import re
from pathlib import Path
from typing import Any

from control_plane.routing import config as routing_config
from control_plane.sandbox import settings

# Fields of the operator's `delivery:` block, and the reconciler's own default.
FIELDS = {
    "reviewer_pool",
    "lead",
    "stall_after",
    "enabled",
    "token_file",
    "forgejo",
    "autonomous_merge",
    "main_check_timeout",
    "owner_gated",
}
# A greenfield project's own lock file and workflow. `.forgejo/**` holds the
# workflow that chooses the check command and the lock path, so it is always gated
# and `delivery.owner_gated` can only ever add to it.
OWNER_GATED_MINIMUM = ".forgejo/**"
OWNER_GATED_FILE = "owner-gated.json"
# Default stall threshold (24 h) and upper bound (720 h = 30 days) for `stall_after`:
# 24 h lets an overnight or 5-hour-quota-paused reviewer finish without false chases
# while still escalating a genuinely forgotten PR within a day; the 720 h cap catches
# typos (such as passing seconds instead of hours) that would silently disable stall
# detection. Re-test stall/escalation timing in `tests/test_review_wake.py` before
# changing either bound.
SLA_HOURS = 24.0
MAX_SLA_HOURS = 24 * 30
# The agent-ID reviewer and pool, replaced by `reviewer_pool` (M3.2-R5).
RETIRED = ("reviewer", "pool")
# `parse` skips the routing cross-check unless the settings loader passes routing.
UNCHECKED: Any = object()


def _agent(value: object, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", value
    ):
        raise ValueError(f"{label} must be a Paperclip agent ID")
    return value


def _argument(value: str, label: str) -> str:
    """A unit `ExecStart` argument: systemd splits on whitespace, so none may be in it."""
    if not value or not re.fullmatch(r"[A-Za-z0-9._:/@+=,-]{1,200}", value):
        raise ValueError(f"{label} must be a single unquoted argument")
    return value


def _who(conf: dict[str, Any], result: dict[str, Any]) -> None:
    """The agents a delivery block names, validated."""
    if "lead" in conf:
        result["lead"] = _agent(conf["lead"], "delivery.lead")
    if "reviewer_pool" in conf:
        result["reviewer_pool"] = routing_config.pool_name_of(
            conf["reviewer_pool"], "delivery.reviewer_pool"
        )


def _when(conf: dict[str, Any], result: dict[str, Any]) -> None:
    """The timing and on/off switches a delivery block names, validated."""
    if "stall_after" in conf:
        hours = conf["stall_after"]
        if type(hours) not in (int, float) or not 0 <= hours <= MAX_SLA_HOURS:
            raise ValueError("delivery.stall_after must be hours between 0 and 720")
        result["stall_after"] = float(hours)
    if "enabled" in conf and type(conf["enabled"]) is not bool:
        raise ValueError("delivery.enabled must be true or false")
    result["enabled"] = conf.get("enabled", True)
    # Off unless the operator says so: only the `reference` sandbox turns it on.
    if "autonomous_merge" in conf and type(conf["autonomous_merge"]) is not bool:
        raise ValueError("delivery.autonomous_merge must be true or false")
    if result["enabled"] or "autonomous_merge" in conf:
        result["autonomous_merge"] = conf.get("autonomous_merge", False)
    if "main_check_timeout" in conf:
        minutes = conf["main_check_timeout"]
        if type(minutes) not in (int, float) or not 1 <= minutes <= 24 * 60:
            raise ValueError(
                "delivery.main_check_timeout must be minutes between 1 and 1440"
            )
        result["main_check_timeout"] = float(minutes)


def _owner_gated(value: object) -> list[str]:
    """The operator's owner-gated globs, with the fixed minimum always first."""
    if not isinstance(value, list) or not value:
        raise ValueError("delivery.owner_gated must be a non-empty list of globs")
    globs: list[str] = []
    for glob in value:
        if not isinstance(glob, str) or not glob or any(ord(c) < 32 for c in glob):
            raise ValueError("delivery.owner_gated entries must be path globs")
        if glob.startswith("!"):
            raise ValueError(
                f"delivery.owner_gated entries can't start with '!': "
                f"{OWNER_GATED_MINIMUM} is always gated"
            )
        if glob not in globs:
            globs.append(glob)
    if OWNER_GATED_MINIMUM not in globs:
        globs.insert(0, OWNER_GATED_MINIMUM)
    return globs


def parse(
    value: object, directory: Path | None = None, routing: Any = UNCHECKED
) -> dict[str, Any]:
    """The operator's `delivery:` block, or the defaults when it is absent.

    `reviewer_pool` names the routing pool whose available members review heads
    (`delivery.reviewer` and `delivery.pool` are retired); `lead` is the agent that
    names who hears of a red `main`. `token_file` is the read-only
    Forgejo credential the service reads at start, and `enabled` defaults to true:
    a sandbox with a Forgejo team wants the loop closed without being asked.
    """
    if value is None:
        return {}
    for retired in RETIRED:
        if isinstance(value, dict) and retired in value:
            raise ValueError(
                f"delivery.{retired} is retired: name a routing pool with "
                "delivery.reviewer_pool instead of agent IDs."
            )
    conf = settings.mapping(value, FIELDS, "delivery")
    result: dict[str, Any] = {}
    _who(conf, result)
    _when(conf, result)
    if result["enabled"] and "reviewer_pool" not in result:
        raise ValueError("delivery.reviewer_pool is required when delivery is enabled")
    if "token_file" in conf:
        result["token_file"] = settings.file_ref(
            conf["token_file"], directory or Path.cwd(), "delivery.token_file"
        )
    if "forgejo" in conf:
        result["forgejo"] = _argument(conf["forgejo"], "delivery.forgejo")
    if routing is not UNCHECKED and result["enabled"]:
        routing_config.require_pool(result.get("reviewer_pool"), routing)
    if "owner_gated" in conf:
        result["owner_gated"] = _owner_gated(conf["owner_gated"])
    return result
