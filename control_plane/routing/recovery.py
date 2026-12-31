"""Release only native recovery holds owned by a provider-limit run.

This module never invents a hold and never uses ``completed`` as a recovery
outcome. The optional ``reconciler`` argument is Campo's existing board-owner
caller. The router passes it only for a caller explicitly marked as such; an
agent key is not a fallback credential.

Paperclip owns the wake. A resolve that carries ``executionReconciliation`` is stored
with a pending continuation, and Paperclip's own sweep wakes the assignee once, even
after a lost reply. Campo therefore sends no resume request of its own.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from control_plane.clients.http import ClientError
from control_plane.routing import limits

Call = Any
CAUSE = "legacy_execution_requires_reconciliation"
MARKER = "campo:limit-recovery"
MAX_RELEASES = 3
RELEASE_MARKER = re.compile(
    r"<!-- campo:limit-recovery:([^:\s]+):([^:\s]+)(?::([^>]*?))? -->"
)
# Paperclip rejects a "restored" outcome that returns to any other open status.
SAFE_SOURCE_STATUSES = {"todo", "in_review"}


class UnreadableHoldError(ValueError):
    """Paperclip's reads are missing, malformed or disagree, so nothing is released."""


def is_board_owner(call: Call | None) -> bool:
    """Whether a caller was constructed from Campo's owner session."""
    if call is None:
        return False
    if getattr(call, "board_owner", False) is True:
        return True
    return getattr(getattr(call, "__self__", None), "board_owner", False) is True


def owner_caller(call: Call | None) -> Call | None:
    """Return only a caller explicitly constructed as the board owner."""
    return call if is_board_owner(call) else None


def _run_time(run: Mapping[str, Any]) -> datetime:
    return (
        limits.moment(run.get("finishedAt"))
        or limits.moment(run.get("startedAt"))
        or datetime.min.replace(tzinfo=UTC)
    )


def _latest_run(runs: list[Mapping[str, Any]], issue: str) -> Mapping[str, Any] | None:
    matching = [
        (index, run) for index, run in enumerate(runs) if limits.issue_id(run) == issue
    ]
    if not matching:
        return None
    # Paperclip lists newest first. The index tie-break keeps that order when
    # two records have the same timestamp.
    return max(matching, key=lambda item: (_run_time(item[1]), -item[0]))[1]


def _object(source: Mapping[str, Any], key: str) -> Mapping[str, Any] | None:
    """Return an object or an explicit null; anything else is not a safe answer."""
    if key not in source:
        raise UnreadableHoldError(f"{key} is missing")
    value = source[key]
    if value is not None and not isinstance(value, Mapping):
        raise UnreadableHoldError(f"{key} is not an object")
    return value


def _action_ids(
    action: Mapping[str, Any] | None, blocker: Mapping[str, Any] | None
) -> set[str]:
    """Return every recovery action ID that the action and blocker name."""
    found = {str(action.get("id") or "")} if action else set()
    if blocker:
        found |= {
            str(blocker[key])
            for key in ("id", "actionId", "recoveryActionId")
            if blocker.get(key)
        }
    return found


def _task_problem(issue: Mapping[str, Any], run: Mapping[str, Any]) -> str | None:
    """Say why the task itself rules out a release, whatever its hold says."""
    if not issue.get("status") or issue["status"] in {"done", "cancelled"}:
        return "held:issue-state"
    if issue.get("activeRun") or issue.get("assigneeUserId"):
        return "held:live-or-owner"
    if str(issue.get("executionRunId") or run["id"]) != str(run["id"]):
        return "held:newer-run"
    # Paperclip wakes only the agent that owned the task when the run stopped.
    if str(issue.get("assigneeAgentId") or "") != str(run.get("agentId") or ""):
        return "held:reassigned"
    return None


def _evidence(source: Mapping[str, Any] | None) -> Mapping[str, Any]:
    evidence = source.get("evidence") if source else None
    return evidence if isinstance(evidence, Mapping) else {}


def _identity(action: Mapping[str, Any] | None) -> tuple[Any, ...] | None:
    """Return the fields that both reads of one recovery action must share.

    Paperclip builds both copies from the same stored row. Timestamps and live
    activity can move between two reads, so they are left out.
    """
    if action is None:
        return None
    evidence = _evidence(action)
    fields = [action.get(key) for key in ("id", "cause", "status", "runId")]
    return (*fields, evidence.get("runId"), evidence.get("sourceRunId"))


def _check_execution(
    api: Call, issue: Mapping[str, Any], action: Mapping[str, Any] | None, run_id: str
) -> str | None:
    """Compare the separate execution read with the issue it belongs to."""
    execution = api(f"/api/issues/{issue['id']}/execution")
    if not isinstance(execution, Mapping) or not execution.get("runId"):
        raise UnreadableHoldError("execution names no run")
    if str(execution["runId"]) != run_id:
        return "held:newer-run"
    current = _object(execution, "recoveryAction")
    blocker = issue.get("executionBlocker") or {}
    if (
        (current or {}).get("status") in {"resolved", "cancelled"}
        and (current or {}).get("id") == blocker.get("recoveryActionId")
        and not _target(action, blocker)
    ):
        # The closed action behind a settled hold agrees with "no active action".
        current = None
    if _identity(current) != _identity(action):
        raise UnreadableHoldError("issue and execution describe different actions")
    return None


def _hold_problem(api: Call, issue: Any, run: Mapping[str, Any]) -> str | None:
    """Say why this issue's hold must stay, or return None when it is releasable.

    The issue and its execution are separate reads. They must agree, because a
    release based on one stale half could restart work that has moved on.
    """
    if not isinstance(issue, Mapping):
        raise UnreadableHoldError("issue is not an object")
    run_id = str(run["id"])
    if problem := _task_problem(issue, run):
        return problem
    action = _object(issue, "activeRecoveryAction")
    blocker = _object(issue, "executionBlocker")
    if action is None and blocker is None:
        return "no-hold"
    if problem := _check_execution(api, issue, action, run_id):
        return problem
    if not _matches_hold(issue, action, blocker, run_id):
        return "held:other-blocker"
    if len(_action_ids(action, blocker)) > 1:
        raise UnreadableHoldError("action and blocker name different actions")
    return None if _target(action, blocker) else "held:settled-by-paperclip"


def _target(
    action: Mapping[str, Any] | None, blocker: Mapping[str, Any] | None
) -> str | None:
    """Return the action to resolve.

    A blocker with only ``recoveryActionId`` is Paperclip's final no-replay decision.
    Reopening it needs an owner's evidence, so it is never a target here.
    """
    blocker = blocker or {}
    found = (action or {}).get("id") or blocker.get("id") or blocker.get("actionId")
    return str(found) if found else None


def _matches_hold(
    issue: Mapping[str, Any],
    action: Mapping[str, Any] | None,
    blocker: Mapping[str, Any] | None,
    run_id: str,
) -> bool:
    sources = [source for source in (action, blocker) if source is not None]
    if not any(source.get("cause") == CAUSE for source in sources):
        return False
    correlated = False
    for source in sources:
        # A projected hold is a read-only view, not a stored action.
        if source.get("executionBlockerOnly"):
            return False
        if source.get("cause") not in (None, CAUSE):
            return False
        if source.get("status") not in (None, "active"):
            return False
        for source_run in (_evidence(source).get("runId"), source.get("runId")):
            if source_run:
                if str(source_run) != run_id:
                    return False
                correlated = True
    # Some executionBlocker responses omit the nested run ID. The issue's
    # executionRunId is an additional exact correlation, never a substitute for
    # a conflicting action or blocker run ID.
    return correlated or str(issue.get("executionRunId") or "") == run_id


def _source_status(issue: Mapping[str, Any], action: Mapping[str, Any] | None) -> str:
    value = (
        (action or {}).get("sourceIssueStatus")
        or _evidence(action).get("sourceIssueStatus")
        or (issue.get("executionBlocker") or {}).get("sourceIssueStatus")
        or issue.get("recoverySourceStatus")
        or "todo"
    )
    return value if value in SAFE_SOURCE_STATUSES else "todo"


def _payload(issue: Mapping[str, Any], run_id: str) -> dict[str, Any]:
    action = issue["activeRecoveryAction"]
    return {
        # Naming the action makes a repeat safe: Paperclip answers it as a replay.
        "actionId": _target(action, issue["executionBlocker"]),
        "outcome": "restored",
        "sourceIssueStatus": _source_status(issue, action),
        "executionReconciliation": {
            "runId": run_id,
            "providerStopped": True,
            "actionOutcome": "mixed",
            "outcomeEvidence": (
                f"Provider limit stopped run {run_id}. Earlier push, comment, or "
                "branch actions are unknown; check what the run already did before "
                "repeating any action."
            ),
        },
    }


def _ready(agent: Mapping[str, Any] | None) -> bool:
    if agent is None:
        # Direct callers may not have an agent snapshot. The router supplies one
        # and therefore enforces readiness whenever it is available.
        return True
    return bool(
        not agent.get("pausedAt")
        and agent.get("status") in {"idle", "active"}
        and agent.get("lifecycleState") not in {"pausing", "resuming", "verifying"}
    )


def _release_marker(issue: str, run_id: str, reset: datetime) -> str:
    stamp = reset.isoformat().replace("+00:00", "Z")
    return f"<!-- {MARKER}:{issue}:{run_id}:reset={stamp} -->"


def _write_receipt(api: Call, issue: str, run_id: str, reset: datetime) -> None:
    """Record the release attempt before it happens, without resuming the agent.

    The receipt is never deleted. After a lost reply nobody can tell whether the
    release was stored, and another router may rely on the same receipt.
    """
    body = (
        f"Provider limit run {run_id} stopped before completion. The recovery "
        "outcome is mixed. Check what this run already pushed, commented, or "
        "changed on the branch before continuing.\n\n"
        + _release_marker(issue, run_id, reset)
    )
    api(
        f"/api/issues/{issue}/comments",
        {
            "body": body,
            "resume": False,
            # Paperclip stores one owner comment per request ID.
            "clientRequestId": str(uuid5(NAMESPACE_URL, body)),
        },
    )


@dataclass(frozen=True)
class ReleaseRecord:
    """One durable release comment, with its provider reset when known."""

    run_id: str
    reset: datetime | None


def _release_records(
    api: Call, issue: str, runs: list[Mapping[str, Any]]
) -> list[ReleaseRecord] | None:
    """Read release history and fail closed if reading fails."""
    try:
        rows = api(f"/api/issues/{issue}/comments")
    except Exception:
        return None
    if not isinstance(rows, list):
        return None
    by_run = {str(row.get("id")): row for row in runs if row.get("id")}
    records: list[ReleaseRecord] = []
    for row in rows:
        if not isinstance(row, Mapping):
            return None
        for found in RELEASE_MARKER.finditer(str(row.get("body") or "")):
            if found.group(1) != issue:
                continue
            run_id = found.group(2)
            raw = found.group(3) or ""
            reset = (
                limits.moment(raw.removeprefix("reset="))
                if raw.startswith("reset=")
                else None
            )
            if reset is None:
                # Older markers did not store the reset. Recover it from the
                # run ledger; an unknown reset must not authorize another release.
                previous = by_run.get(run_id)
                hit = limits.classify_run(previous) if previous else None
                reset = hit.reset if hit else None
            records.append(ReleaseRecord(run_id, reset))
    return records


def _history_guard(
    records: list[ReleaseRecord], run_id: str, reset: datetime
) -> str | None:
    """Require a later reset on re-hold and enforce the cap on other runs.

    This run's own receipt is not a refusal. Paperclip never holds a reconciled run
    again, so a receipt beside a live hold means that the earlier attempt failed.
    """
    others = {record.run_id: record for record in records if record.run_id != run_id}
    if len(others) >= MAX_RELEASES:
        return "held:owner-review"
    resets = [record.reset for record in others.values()]
    if any(previous is None for previous in resets):
        return "held:history-unknown"
    if any(previous is not None and reset <= previous for previous in resets):
        return "held:awaiting-next-reset"
    return None


def _resolve(reconciler: Call, issue_id: str, body: dict[str, Any]) -> str:
    """Resolve the hold and report only what Paperclip's reply proves."""
    try:
        reply = reconciler(
            f"/api/issues/{issue_id}/recovery-actions/resolve", body, "POST"
        )
    except ClientError as error:
        if error.status == 403:
            return "held:board-only"
        if error.status is not None and 400 <= error.status < 500:
            return "held:resolve-failed"
        return "unknown:resolve-reply-lost"
    except Exception:
        return "unknown:resolve-reply-lost"
    # A replay can return an action that someone else cancelled, so a 2xx status
    # alone does not prove that this run was released. The stored outcome must be
    # the one sent here, on the action named here.
    sent = body["executionReconciliation"]
    try:
        action = reply["recoveryAction"]
        stored = action["evidence"]["executionReconciliation"]
        released = action["id"] == body["actionId"] and all(
            stored[key] == sent[key]
            for key in ("runId", "providerStopped", "actionOutcome")
        )
    except (KeyError, TypeError):
        released = False
    return "released:mixed" if released else "unknown:release-unconfirmed"


def _read_hold(
    api: Call, issue_id: str, run: Mapping[str, Any]
) -> tuple[Mapping[str, Any], str | None]:
    """Read the issue now and say why its hold must stay, if it must."""
    try:
        issue = api(f"/api/issues/{issue_id}")
        return issue, _hold_problem(api, issue, run)
    except Exception:
        return {}, "held:read-failed"


def _record_attempt(
    reconciler: Call,
    run: Mapping[str, Any],
    reset: datetime,
    records: list[ReleaseRecord] | None,
) -> str | None:
    """Apply the release history and leave one receipt, or say why not."""
    run_id = str(run["id"])
    if records is None:
        return "held:history-unknown"
    if problem := _history_guard(records, run_id, reset):
        return problem
    if any(record.run_id == run_id for record in records):
        return None
    try:
        _write_receipt(reconciler, str(limits.issue_id(run)), run_id, reset)
    except Exception:
        return "held:comment-failed"
    return None


def _release_one(
    api: Call,
    reconciler: Call,
    run: Mapping[str, Any],
    runs: list[Mapping[str, Any]],
    agents: Mapping[str, Mapping[str, Any]],
) -> str:
    """Release one hold, or leave it for the next pass to retry from the start."""
    issue_id = limits.issue_id(run)
    run_id = str(run.get("id") or "")
    hit = limits.classify_run(run)
    if not issue_id or not run_id:
        return "held:missing-issue"
    if hit is None or hit.reset is None:
        return "held:not-due"
    if _latest_run(runs, issue_id) is not run:
        return "held:newer-run"
    _, problem = _read_hold(api, issue_id, run)
    if problem:
        return problem
    if not _ready(agents.get(str(run.get("agentId") or ""))):
        return "held:agent-not-ready"
    records = _release_records(api, issue_id, runs)
    problem = _record_attempt(reconciler, run, hit.reset, records)
    if problem:
        return problem
    # Paperclip's resolve does not compare the task's status or owner with what was
    # read here. Reading again just before it keeps that window to one request.
    issue, problem = _read_hold(api, issue_id, run)
    return problem or _resolve(reconciler, issue_id, _payload(issue, run_id))


def reconcile_limits(  # noqa: PLR0913 -- recovery inputs plus the explicit off switch
    api: Call,
    runs: Iterable[Mapping[str, Any]],
    agents: Iterable[Mapping[str, Any]],
    now: datetime,
    *,
    reconciler: Call | None = None,
    enabled: bool = True,
) -> dict[str, str]:
    """Reconcile due limit runs; no owner caller means every hold stays held.

    ``enabled=False`` is the routing setting that turns recovery off. It performs no
    reads or writes and leaves every hold untouched.
    """
    if not enabled:
        return {}
    rows = list(runs)
    by_agent = {str(agent["id"]): agent for agent in agents}
    candidates_by_issue: dict[str, Mapping[str, Any]] = {}
    for run in rows:
        hit = limits.classify_run(run)
        if (
            hit is None
            or hit.kind != limits.PROVIDER_429
            or hit.reset is None
            or hit.reset > now
            or not hit.issue_id
            or not hit.source_run_id
        ):
            continue
        # Only the newest limit candidate for an issue is eligible. In
        # particular, an older candidate must not overwrite a successful
        # recovery result with a later "newer run" status.
        previous = candidates_by_issue.get(hit.issue_id)
        if previous is None or _run_time(run) > _run_time(previous):
            candidates_by_issue[hit.issue_id] = run
    candidates = list(candidates_by_issue.values())
    reconciler = owner_caller(reconciler)
    if reconciler is None:
        return {
            f"recovery:{limits.issue_id(run)}": "held:no-board-owner"
            for run in candidates
        }
    done: dict[str, str] = {}
    for run in candidates:
        issue = limits.issue_id(run) or "unknown"
        done[f"recovery:{issue}"] = _release_one(api, reconciler, run, rows, by_agent)
    return done


# A short alias for control-plane callers.
reconcile = reconcile_limits
