"""Declarative Paperclip scheduled routines reconciled by Campo identity.

Campo seeds agents with `intervalSec: 0` and `wakeOnAssignment: true`, so an
empty task queue leaves an open-ended objective idle. Reusing Paperclip's native
routines API (`/api/companies/{id}/routines` and `/api/routines/{id}/triggers`)
lets a sandbox declare recurring reassessments alongside its team without a
separate scheduler. Re-applying reconciles routines idempotently by embedded
slug marker and pauses removed or disabled Campo-managed routines without
touching user-created ones.
"""

import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from control_plane.sandbox import settings, staffing

Call = Callable[..., Any]

MARKER_PREFIX = "<!-- campo:routine:"
MARKER_SUFFIX = " -->"
MARKER_RE = re.compile(r"<!-- campo:routine:([a-z0-9][a-z0-9_-]{0,63}) -->")
TRIGGER_LABEL = "campo:schedule"
PRIORITIES = ("low", "medium", "high", "critical")
# Matches Paperclip's `ROUTINE_CONCURRENCY_POLICIES` and
# `ROUTINE_CATCH_UP_POLICIES` in `packages/shared/src/constants.ts`.
# Default `coalesce_if_active` + `skip_missed` prevents overlapping reassessment
# runs or burst catch-ups after a sandbox pause; retest against Paperclip's
# routine validator before adding or renaming values.
CONCURRENCY_POLICIES = ("coalesce_if_active", "always_enqueue", "skip_if_active")
CATCH_UP_POLICIES = ("skip_missed", "enqueue_missed_with_cap")
CRON_FIELDS = 5


def marker_for(slug: str) -> str:
    return f"{MARKER_PREFIX}{slug}{MARKER_SUFFIX}"


def slug_from(routine: Mapping[str, Any]) -> str | None:
    desc = routine.get("description")
    if not isinstance(desc, str):
        return None
    found = MARKER_RE.search(desc)
    return found.group(1) if found else None


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value.strip()


def _cron(value: Any, label: str) -> str:
    text = _text(value, label)
    if len(text.split()) != CRON_FIELDS:
        raise ValueError(f"{label} must be a 5-field cron expression")
    return text


def parse(conf: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the optional top-level `routines` mapping in sandbox YAML."""
    if "routines" not in conf:
        return {}
    raw = conf["routines"]
    if not isinstance(raw, dict):
        raise ValueError("routines must be a mapping of slug to routine settings")
    parsed: dict[str, dict[str, Any]] = {}
    for key, value in raw.items():
        slug = staffing.slug(key, "routines key")
        label = f"routines.{slug}"
        item = settings.mapping(
            value,
            {
                "title",
                "assignee",
                "cron",
                "timezone",
                "description",
                "enabled",
                "priority",
                "concurrency_policy",
                "catch_up_policy",
            },
            label,
        )
        title = _text(item.get("title"), f"{label}.title")
        assignee = staffing.slug(item.get("assignee"), f"{label}.assignee")
        cron = _cron(item.get("cron"), f"{label}.cron")
        timezone = _text(item.get("timezone", "UTC"), f"{label}.timezone")
        description = item.get("description", "")
        if not isinstance(description, str):
            raise ValueError(f"{label}.description must be a string")
        enabled = item.get("enabled", True)
        if type(enabled) is not bool:
            raise ValueError(f"{label}.enabled must be true or false")
        priority = item.get("priority", "medium")
        if priority not in PRIORITIES:
            raise ValueError(f"{label}.priority must be one of {', '.join(PRIORITIES)}")
        concurrency = item.get("concurrency_policy", "coalesce_if_active")
        if concurrency not in CONCURRENCY_POLICIES:
            raise ValueError(
                f"{label}.concurrency_policy must be one of "
                f"{', '.join(CONCURRENCY_POLICIES)}"
            )
        catch_up = item.get("catch_up_policy", "skip_missed")
        if catch_up not in CATCH_UP_POLICIES:
            raise ValueError(
                f"{label}.catch_up_policy must be one of {', '.join(CATCH_UP_POLICIES)}"
            )
        parsed[slug] = {
            "title": title,
            "assignee": assignee,
            "cron": cron,
            "timezone": timezone,
            "description": description.strip(),
            "enabled": enabled,
            "priority": priority,
            "concurrency_policy": concurrency,
            "catch_up_policy": catch_up,
        }
    return {"routines": parsed}


def resolve_assignee(agents: Iterable[Mapping[str, Any]], identity: str) -> str:
    """Resolve a Paperclip agent UUID by `campoIdentity` (or `campoRole == lead`)."""
    lead_fallback = ""
    for agent in agents:
        meta = agent.get("metadata") or {}
        if not isinstance(meta, dict):
            continue
        if meta.get("campoIdentity") == identity:
            return str(agent["id"])
        if identity == "lead" and meta.get("campoRole") == "lead" and not lead_fallback:
            lead_fallback = str(agent["id"])
    if lead_fallback:
        return lead_fallback
    raise RuntimeError(f"Routine assignee identity {identity!r} not found in Paperclip")


def _body(
    slug: str, spec: Mapping[str, Any], assignee_id: str, project_id: str | None
) -> dict[str, Any]:
    marker = marker_for(slug)
    desc = f"{spec['description']}\n\n{marker}" if spec["description"] else marker
    payload: dict[str, Any] = {
        "title": spec["title"],
        "description": desc,
        "assigneeAgentId": assignee_id,
        "priority": spec["priority"],
        "status": "active" if spec["enabled"] else "paused",
        "concurrencyPolicy": spec["concurrency_policy"],
        "catchUpPolicy": spec["catch_up_policy"],
    }
    if project_id is not None:
        payload["projectId"] = project_id
    return payload


def _reconcile_trigger(
    api: Call, routine_id: str, existing: Mapping[str, Any], spec: Mapping[str, Any]
) -> str:
    triggers = existing.get("triggers")
    if not isinstance(triggers, list):
        detail = api(f"/api/routines/{routine_id}")
        triggers = detail.get("triggers") if isinstance(detail, dict) else []
    schedule = next(
        (
            t
            for t in (triggers or [])
            if isinstance(t, dict)
            and t.get("kind") == "schedule"
            and t.get("label") == TRIGGER_LABEL
        ),
        None,
    )
    want = {
        "cronExpression": spec["cron"],
        "timezone": spec["timezone"],
        "enabled": spec["enabled"],
    }
    if schedule is None:
        api(
            f"/api/routines/{routine_id}/triggers",
            {"kind": "schedule", "label": TRIGGER_LABEL, **want},
            "POST",
        )
        return "created"
    changed = any(schedule.get(k) != v for k, v in want.items())
    if changed:
        api(f"/api/routine-triggers/{schedule['id']}", want, "PATCH")
        return "updated"
    return "unchanged"


def reconcile(
    api: Call,
    company_id: str,
    declared: Mapping[str, Mapping[str, Any]],
    agents: Iterable[Mapping[str, Any]],
    *,
    project_id: str | None = None,
) -> dict[str, str]:
    """Create, update, or pause Campo-managed Paperclip routines idempotently."""
    agent_rows = list(agents)
    existing_rows = api(f"/api/companies/{company_id}/routines") or []
    managed: dict[str, Mapping[str, Any]] = {}
    for row in existing_rows:
        if isinstance(row, dict):
            slug = slug_from(row)
            if slug is not None:
                managed[slug] = row
    actions: dict[str, str] = {}
    for slug, spec in sorted(declared.items()):
        assignee_id = resolve_assignee(agent_rows, spec["assignee"])
        payload = _body(slug, spec, assignee_id, project_id)
        current = managed.get(slug)
        if current is None:
            created = api(f"/api/companies/{company_id}/routines", payload, "POST")
            _reconcile_trigger(api, str(created["id"]), created, spec)
            actions[slug] = "created"
            continue
        rid = str(current["id"])
        diff = any(current.get(k) != v for k, v in payload.items())
        if diff:
            api(f"/api/routines/{rid}", payload, "PATCH")
        trig_action = _reconcile_trigger(api, rid, current, spec)
        actions[slug] = (
            "updated" if (diff or trig_action != "unchanged") else "unchanged"
        )
    # Pause any Campo-managed routine removed from config; never touch user routines.
    for slug, current in sorted(managed.items()):
        if slug in declared or current.get("status") == "paused":
            continue
        api(f"/api/routines/{current['id']}", {"status": "paused"}, "PATCH")
        actions[slug] = "paused"
    return actions
