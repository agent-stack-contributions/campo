"""Declarative standing team missions reconciled as Paperclip standing queues.

A mission is a durable business outcome a team keeps pursuing after a curated
epic ends. Campo does not run a discovery loop. Each declared mission becomes
one in-progress issue assigned to the lead -- the standing queue. The queue
carries the outcome, the permitted discovery sources and the active window,
and a one-time monitor wake for the first meaningful trigger. The lead then
decides, on that wake or on a human assignment, whether a finding is
material, reuses an existing issue when one covers it, or opens a child
issue under the queue when no tracker ticket exists yet. An immaterial
finding is declined on the queue with a reason and the team waits for the
next meaningful trigger; capacity alone never justifies inventing work.
Re-applying reconciles queues idempotently by an embedded slug marker and
moves removed or disabled missions to ``backlog`` without touching their
children or any issue a person created by hand. ``first_check_at`` is
creation-only: changing it in config does not re-arm a monitor check the
lead may already have handled. A queue created (or parked) outside its
window carries no monitor; when a later apply activates it, the first
check is armed again only if it has not been handled yet (no monitor on
the queue) and its time has not passed.
"""

import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.error import HTTPError, URLError

from control_plane.sandbox import settings, staffing
from control_plane.sandbox.mission_queue import (
    PRIORITIES,
    REPORTING_MODES,
    SOURCES,
    _active,
    _parse_dt,
    _zulu,
    default_execution_policy,
)
from control_plane.sandbox.mission_queue import describe as describe
from control_plane.sandbox.mission_queue import queue_payload as queue_payload
from control_plane.sandbox.mission_queue import slug_from as slug_from

Call = Callable[..., Any]

OPEN_STATUSES = {"todo", "in_progress", "blocked", "backlog", "in_review"}


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value.strip()


def _timestamp(value: Any, label: str) -> str:
    text = _text(value, label)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{label} must be an ISO 8601 timestamp in UTC") from None
    offset = parsed.utcoffset()
    if parsed.tzinfo is None or offset is None or offset.total_seconds() != 0:
        raise ValueError(f"{label} must be an ISO 8601 timestamp in UTC")
    return text


def _choice(value: object, choices: tuple[str, ...], label: str) -> None:
    if value not in choices:
        raise ValueError(f"{label} must be one of {', '.join(choices)}")


def _parse_one(slug: str, value: Any) -> dict[str, Any]:
    label = f"missions.{slug}"
    # No cron, interval, polling or utilization fields: discovery waits
    # for a meaningful trigger, so those keys are refused, not ignored.
    item = settings.mapping(
        value,
        {
            "title",
            "outcome",
            "assignee",
            "sources",
            "starts_at",
            "ends_at",
            "first_check_at",
            "priority",
            "reporting",
            "enabled",
            "materiality",
            "instructions",
        },
        label,
    )
    sources = item.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ValueError(f"{label}.sources must be a non-empty list")
    if any(source not in SOURCES for source in sources):
        raise ValueError(f"{label}.sources must be drawn from {', '.join(SOURCES)}")
    if len(set(sources)) != len(sources):
        raise ValueError(f"{label}.sources must not repeat a source")
    starts_at = _timestamp(item.get("starts_at"), f"{label}.starts_at")
    ends_at = _timestamp(item.get("ends_at"), f"{label}.ends_at")
    if _parse_dt(ends_at) <= _parse_dt(starts_at):
        raise ValueError(f"{label}.ends_at must be after {label}.starts_at")
    first_check_at = _timestamp(item.get("first_check_at"), f"{label}.first_check_at")
    if not _parse_dt(starts_at) <= _parse_dt(first_check_at) < _parse_dt(ends_at):
        raise ValueError(f"{label}.first_check_at must lie inside the active window")
    # Default enabled=True: a declared mission is meant to run; disabling
    # is an explicit opt-out, not the absence of a flag.
    enabled = item.get("enabled", True)
    if type(enabled) is not bool:
        raise ValueError(f"{label}.enabled must be true or false")
    # Default priority="medium": the middle of PRIORITIES, so an unnamed
    # mission neither jumps nor trails other standing work.
    priority = item.get("priority", "medium")
    _choice(priority, PRIORITIES, f"{label}.priority")
    # Default reporting="per_child" preserves existing queue text byte-identically
    # on upgrade and matches older guests that ignore this key. Changing the default
    # requires updating tests/fixtures/mission_per_child.txt and docs/configuration.md.
    reporting = item.get("reporting", "per_child")
    _choice(reporting, REPORTING_MODES, f"{label}.reporting")
    materiality = item.get("materiality", "")
    if not isinstance(materiality, str):
        raise ValueError(f"{label}.materiality must be a string")
    instructions = item.get("instructions", "")
    if not isinstance(instructions, str):
        raise ValueError(f"{label}.instructions must be a string")
    return {
        "title": _text(item.get("title"), f"{label}.title"),
        "outcome": _text(item.get("outcome"), f"{label}.outcome"),
        # Default assignee="lead": the standing queue is the lead's work
        # until a config names another agent.
        "assignee": staffing.slug(item.get("assignee", "lead"), f"{label}.assignee"),
        "sources": list(sources),
        "starts_at": starts_at,
        "ends_at": ends_at,
        "first_check_at": first_check_at,
        "enabled": enabled,
        "priority": priority,
        "reporting": reporting,
        "materiality": materiality.strip(),
        "instructions": instructions.strip(),
    }


def parse(conf: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the optional top-level `missions` mapping in sandbox YAML."""
    if "missions" not in conf:
        return {}
    raw = conf["missions"]
    if not isinstance(raw, dict):
        raise ValueError("missions must be a mapping of slug to mission settings")
    parsed: dict[str, dict[str, Any]] = {}
    for key, value in raw.items():
        slug = staffing.slug(key, "missions key")
        parsed[slug] = _parse_one(slug, value)
    return {"missions": parsed}


def _list_issues(api: Call, company_id: str) -> list[dict[str, Any]]:
    # Cap: 100 pages of 100 = 10000 issues. Silently stopping at the cap
    # would miss a managed queue, creating a duplicate and skipping its
    # parking; failing loudly forces the cap to be raised deliberately.
    # Before changing it, test a company at and just past the cap.
    found: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for offset in range(0, 10000, 100):
        rows = (
            api(f"/api/companies/{company_id}/issues?limit=100&offset={offset}") or []
        )
        if not rows:
            break
        for row in rows:
            if not isinstance(row, dict):
                continue
            issue_id = row.get("id")
            if isinstance(issue_id, str):
                if issue_id in seen_ids:
                    continue
                seen_ids.add(issue_id)
            found.append(row)
        if len(rows) < 100:
            break
        if offset + 100 >= 10000:
            raise RuntimeError(
                "Issue list exceeded the 10000-issue pagination cap; "
                "raise the cap deliberately rather than risking "
                "duplicate standing queues."
            )
    return found


def _full_issue(api: Call, row: Mapping[str, Any]) -> Mapping[str, Any]:
    """Fetch the full issue; abort instead of patching from incomplete list rows."""
    issue_id = row.get("id")
    if not isinstance(issue_id, str):
        return row
    detail = api(f"/api/issues/{issue_id}")
    if not isinstance(detail, Mapping):
        raise RuntimeError(
            f"Issue detail fetch for {issue_id!r} returned an unexpected payload."
        )
    return detail


# Statuses an inactive mission parks from. done/cancelled are terminal and
# are never reopened by an apply.
_PARKABLE = {"in_progress", "in_review", "blocked", "todo"}


def _status_change(
    spec: Mapping[str, Any], current: Mapping[str, Any], now: datetime
) -> str | None:
    """Enable/disable or window transitions move a queue in_progress<->backlog.

    While active, only a parked queue activates; a lead or human status
    (done, cancelled, blocked, in_review, in_progress) is preserved. While
    inactive, any open working status parks, not just in_progress.
    """
    if _active(spec, now):
        return "in_progress" if current.get("status") == "backlog" else None
    return "backlog" if current.get("status") in _PARKABLE else None


def _should_update_assignee(current: Mapping[str, Any], assignee_id: str) -> bool:
    """Only retake the assignee on a parked/unstarted queue for the lead.

    A queue in review, assigned to a user, or actively worked may have been
    handed to another agent or person; re-applying must not take it back.
    A config assignee change takes effect when the queue is backlog/todo.
    """
    if current.get("assigneeAgentId") == assignee_id:
        return False
    if current.get("assigneeUserId"):
        return False
    return current.get("status") in {"backlog", "todo"}


def _activation_monitor(
    slug: str,
    spec: Mapping[str, Any],
    current: Mapping[str, Any],
    now: datetime,
) -> dict[str, Any] | None:
    """Re-arm the first check when a parked queue activates.

    Paperclip clears the monitor when a queue moves to backlog, so an
    activated queue would otherwise come back without its wake. Arm it only
    if no monitor survives on the queue (a handled check leaves none to
    preserve here) and the check time has not passed; a passed check is
    left to a human assignment or other work finishing.
    """
    if _parse_dt(spec["first_check_at"]) <= now:
        return None
    policy = current.get("executionPolicy")
    if isinstance(policy, Mapping):
        monitor = policy.get("monitor")
        if isinstance(monitor, Mapping) and monitor.get("nextCheckAt"):
            return None
    armed = dict(policy) if isinstance(policy, Mapping) else default_execution_policy()
    armed["monitor"] = {
        "nextCheckAt": _zulu(spec["first_check_at"]),
        "notes": f"First meaningful discovery check for mission {slug}.",
    }
    return armed


def _reconcile_one(  # noqa: PLR0913 -- mirrors reconcile's apply inputs
    api: Call,
    company_id: str,
    slug: str,
    spec: Mapping[str, Any],
    agent_rows: list[Mapping[str, Any]],
    current: Mapping[str, Any] | None,
    *,
    project_id: str | None,
    now: datetime,
) -> str:
    from control_plane.sandbox.routines import resolve_assignee

    assignee_id = resolve_assignee(agent_rows, spec["assignee"])
    if current is None:
        created = api(
            f"/api/companies/{company_id}/issues",
            queue_payload(slug, spec, assignee_id, project_id, now=now),
            "POST",
        )
        if slug_from(created) != slug:
            raise RuntimeError(
                f"The standing queue for mission {slug!r} was not stored "
                "with its mission marker."
            )
        return "created"
    status_change = _status_change(spec, current, now)
    assignee_update = _should_update_assignee(current, assignee_id)
    # Paperclip only allows a monitor on an agent-assigned issue in
    # in_progress or in_review. A queue handed to a person, or one that
    # this PATCH would leave without an agent assignee, activates
    # without a wake instead of aborting the apply with a 422.
    activation = (
        _activation_monitor(slug, spec, current, now)
        if status_change == "in_progress"
        and not current.get("assigneeUserId")
        and (assignee_update or current.get("assigneeAgentId"))
        else None
    )
    if not (
        current.get("title") != spec["title"]
        or current.get("description") != describe(slug, spec)
        or assignee_update
        or current.get("priority") != spec["priority"]
        or status_change is not None
        or activation is not None
    ):
        return "unchanged"
    patch: dict[str, Any] = {
        "title": spec["title"],
        "description": describe(slug, spec),
        "priority": spec["priority"],
    }
    if assignee_update:
        patch["assigneeAgentId"] = assignee_id
    if status_change is not None:
        patch["status"] = status_change
    if activation is not None:
        patch["executionPolicy"] = activation
    api(f"/api/issues/{current['id']}", patch, "PATCH")
    return "updated"


def _park_removed(
    api: Call,
    managed: dict[str, Mapping[str, Any]],
    declared: Mapping[str, Mapping[str, Any]],
) -> dict[str, str]:
    actions: dict[str, str] = {}
    for slug, current in sorted(managed.items()):
        if slug in declared or current.get("status") not in OPEN_STATUSES:
            continue
        if current.get("status") != "backlog":
            api(f"/api/issues/{current['id']}", {"status": "backlog"}, "PATCH")
        actions[slug] = "paused"
    return actions


def reconcile(  # noqa: PLR0913 -- project and clock are apply inputs
    api: Call,
    company_id: str,
    declared: Mapping[str, Mapping[str, Any]],
    agents: Iterable[Mapping[str, Any]],
    *,
    project_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, str]:
    """Create or update Campo-managed standing queues idempotently.

    A second apply with the same config makes no writes. Disabling or
    removing a mission moves its queue to ``backlog``; children keep their
    parent link and a re-enabled mission returns to ``in_progress``.
    """
    now = now or datetime.now(UTC)
    agent_rows = list(agents)
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for row in _list_issues(api, company_id):
        slug = slug_from(row)
        if slug is not None:
            grouped.setdefault(slug, []).append(_full_issue(api, row))
    managed: dict[str, Mapping[str, Any]] = {}
    duplicates: dict[str, list[Mapping[str, Any]]] = {}
    for slug, candidates in grouped.items():
        ordered = sorted(candidates, key=_canonical_key)
        managed[slug] = ordered[0]
        if len(ordered) > 1:
            duplicates[slug] = ordered[1:]
    actions: dict[str, str] = {}
    for slug, spec in sorted(declared.items()):
        actions[slug] = _reconcile_one(
            api,
            company_id,
            slug,
            spec,
            agent_rows,
            managed.get(slug),
            project_id=project_id,
            now=now,
        )
    actions.update(_park_removed(api, managed, declared))
    _park_duplicates(api, duplicates)
    return actions


_CANONICAL_RANK = {
    "in_progress": 0,
    "in_review": 1,
    "blocked": 2,
    "todo": 3,
    "backlog": 4,
}


def _canonical_key(issue: Mapping[str, Any]) -> tuple[int, str, str]:
    status = str(issue.get("status") or "")
    return (
        _CANONICAL_RANK.get(status, 5),
        str(issue.get("createdAt") or ""),
        str(issue.get("id") or ""),
    )


def _park_duplicates(api: Call, duplicates: dict[str, list[Mapping[str, Any]]]) -> None:
    """Park every extra queue carrying an already-managed slug marker."""
    for extras in duplicates.values():
        for current in extras:
            if (
                current.get("status") in OPEN_STATUSES
                and current.get("status") != "backlog"
            ):
                api(f"/api/issues/{current['id']}", {"status": "backlog"}, "PATCH")


# Marker recording that missions were declared on a previous apply, so
# removing the last mission still parks its queue on the next apply
# without requiring a ``missions`` block to be present.
_DECLARED_MARKER = "missions-declared"


def apply_guest(request: dict[str, Any]) -> None:
    """Reconcile declared missions from the sandbox apply path.

    No-op before a team policy exists, and no-op when missions were never
    declared. Removing the last mission parks its queue (via the marker
    file) without needing a ``missions`` block in the new request.
    """
    from control_plane.sandbox import install, managed_models, team

    directory = install.PRIVATE / "team"
    if not (directory / team.POLICY).is_file():
        return
    declared = request.get("missions") or {}
    if not declared and not (install.PRIVATE / _DECLARED_MARKER).is_file():
        return
    policy = managed_models.read(directory / team.POLICY)
    if not policy.get("companyId"):
        return
    api = team.paperclip_owner(directory, policy)

    # Cold-cache post-restart Paperclip reads (especially paginated issue lists)
    # can transiently time out during upgrade. With Api's 30s default timeout,
    # 3 attempts with 2s/4s linear backoff cap one read at 96s worst-case so it
    # fits guest upgrade timeouts without hanging. Writes and HTTP errors are
    # never retried (avoid duplicate queues or hiding real API errors). Check
    # guest upgrade caller timeouts and Api's default before changing this.
    read_attempts = 3
    read_backoff = 2.0

    def call(path: str, body: Any = None, method: str | None = None) -> Any:
        is_get = body is None and (method is None or method.upper() == "GET")
        attempts = read_attempts if is_get else 1
        for attempt in range(1, attempts + 1):
            try:
                return api.call(path, body, method=method)
            except (TimeoutError, URLError) as exc:
                if isinstance(exc, HTTPError) or attempt >= attempts:
                    raise
                time.sleep(read_backoff * attempt)
        return None

    agents = call(f"/api/companies/{policy['companyId']}/agents") or []
    if declared:
        # Record before reconcile: if a later mission fails after an
        # earlier one created a queue, the marker is already down, so a
        # retry with missions removed still parks the created queue
        # instead of apply_guest returning early and leaving it live.
        (install.PRIVATE / _DECLARED_MARKER).touch(mode=0o600)
    reconcile(
        call,
        str(policy["companyId"]),
        declared,
        agents,
        project_id=policy.get("projectId"),
    )
    if not declared:
        (install.PRIVATE / _DECLARED_MARKER).unlink(missing_ok=True)
