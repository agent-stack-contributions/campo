"""Release only native recovery holds owned by a provider-limit run.

This module never invents a hold and never uses ``completed`` as a recovery
outcome. The optional ``reconciler`` argument is Campo's existing board-owner
caller. The router passes it only for a caller explicitly marked as such; an
agent key is not a fallback credential.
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
SAFE_SOURCE_STATUSES = {"backlog", "todo", "in_progress", "in_review"}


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


def _with_execution(api: Call, issue: Mapping[str, Any]) -> dict[str, Any]:
    """Merge the individually readable execution state into an issue snapshot."""
    state = dict(issue)
    try:
        execution = api(f"/api/issues/{issue['id']}/execution") or {}
    except Exception:
        return state
    if not isinstance(execution, Mapping):
        return state
    for key in (
        "activeRecoveryAction",
        "executionBlocker",
        "activeRun",
        "executionRunId",
        "assigneeAgentId",
        "assigneeUserId",
        "status",
    ):
        if key in execution:
            state[key] = execution[key]
    return state


def _action_for(issue: Mapping[str, Any], api: Call) -> Mapping[str, Any] | None:
    if "activeRecoveryAction" in issue:
        action = issue.get("activeRecoveryAction")
        return action if isinstance(action, Mapping) else None
    try:
        payload = api(f"/api/issues/{issue['id']}/recovery-actions") or {}
    except Exception:
        return None
    action = payload.get("active") if isinstance(payload, Mapping) else None
    return action if isinstance(action, Mapping) else None


def _blocker_for(issue: Mapping[str, Any]) -> Mapping[str, Any] | None:
    blocker = issue.get("executionBlocker")
    return blocker if isinstance(blocker, Mapping) else None


def _matches_hold(
    issue: Mapping[str, Any], action: Mapping[str, Any] | None, run: Mapping[str, Any]
) -> bool:
    run_id = str(run.get("id") or "")
    # A projected hold blocks resume but is not a stored resolution target.
    if action and action.get("executionBlockerOnly"):
        return False
    blocker = _blocker_for(issue)
    sources = [source for source in (action, blocker) if source is not None]
    if not sources or not any(source.get("cause") == CAUSE for source in sources):
        return False
    correlated = False
    for source in sources:
        if source.get("cause") not in (None, CAUSE):
            return False
        if source.get("status") not in (None, "active"):
            return False
        evidence = source.get("evidence")
        evidence = evidence if isinstance(evidence, Mapping) else {}
        source_run = evidence.get("runId") or source.get("runId")
        if source_run:
            if str(source_run) != run_id:
                return False
            correlated = True
    # Some executionBlocker responses omit the nested run ID. The issue's
    # executionRunId is an additional exact correlation, never a substitute for
    # a conflicting action or blocker run ID.
    if not correlated and str(issue.get("executionRunId") or "") != run_id:
        return False
    return True


def _source_status(issue: Mapping[str, Any], action: Mapping[str, Any] | None) -> str:
    evidence = action.get("evidence") if action else None
    evidence = evidence if isinstance(evidence, Mapping) else {}
    value = (
        (action or {}).get("sourceIssueStatus")
        or evidence.get("sourceIssueStatus")
        or (_blocker_for(issue) or {}).get("sourceIssueStatus")
        or issue.get("recoverySourceStatus")
        or "todo"
    )
    return value if value in SAFE_SOURCE_STATUSES else "todo"


def _payload(
    issue: Mapping[str, Any], action: Mapping[str, Any] | None, run: Mapping[str, Any]
) -> dict[str, Any]:
    run_id = str(run["id"])
    body: dict[str, Any] = {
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
    blocker = _blocker_for(issue) or {}
    action_id = (action or {}).get("id") or blocker.get("id") or blocker.get("actionId")
    if action_id:
        body["actionId"] = str(action_id)
    return body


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


def _hold_clear(issue: Mapping[str, Any], api: Call, run_id: str) -> bool:
    del run_id  # Any remaining recovery blocker is a reason to stop, not retry.
    if issue.get("status") == "blocked" or _blocker_for(issue) is not None:
        return False
    # An active action of any cause is also a competing hold. Do not wake the
    # agent until the native recovery state is actually clear.
    return _action_for(issue, api) is None


def _release_marker(issue: str, run_id: str, reset: datetime) -> str:
    stamp = reset.isoformat().replace("+00:00", "Z")
    return f"<!-- {MARKER}:{issue}:{run_id}:reset={stamp} -->"


def _write_comment(api: Call, issue: str, body: str, resume: bool) -> tuple[Any, str]:
    request_id = str(uuid5(NAMESPACE_URL, body))
    response = api(
        f"/api/issues/{issue}/comments",
        {"body": body, "resume": resume, "clientRequestId": request_id},
    )
    return response, request_id


def _comment(
    api: Call, issue: str, run_id: str, reset: datetime, resume: bool
) -> tuple[Any, str, str]:
    """Write the durable release note without implicitly resuming the agent."""
    marker_text = _release_marker(issue, run_id, reset)
    body = (
        f"Provider limit run {run_id} stopped before completion. The recovery "
        "outcome is mixed. Check what this run already pushed, commented, or "
        "changed on the branch before continuing.\n\n" + marker_text
    )
    response, request_id = _write_comment(api, issue, body, resume)
    return response, request_id, marker_text


def _resume_comment(api: Call, issue: str, run_id: str, reset: datetime) -> None:
    """Request the native follow-up after the hold has been verified clear."""
    stamp = reset.isoformat().replace("+00:00", "Z")
    body = (
        f"Recovery hold cleared for provider limit run {run_id} "
        f"(reset {stamp}). Continue from the mixed-outcome note above."
    )
    _write_comment(api, issue, body, True)


def _response_comment_id(response: Any) -> str:
    if not isinstance(response, Mapping):
        return ""
    comment_id = str(response.get("id") or response.get("commentId") or "")
    nested = response.get("comment")
    if not comment_id and isinstance(nested, Mapping):
        comment_id = str(nested.get("id") or nested.get("commentId") or "")
    return comment_id


def _find_comment_id(api: Call, issue: str, request_id: str, marker_text: str) -> str:
    try:
        rows = api(f"/api/issues/{issue}/comments") or []
    except Exception:
        return ""
    for row in reversed(rows):
        if not isinstance(row, Mapping):
            continue
        same_request = str(row.get("clientRequestId") or "") == request_id
        same_marker = bool(marker_text) and marker_text in str(row.get("body") or "")
        if same_request or same_marker:
            comment_id = str(row.get("id") or row.get("commentId") or "")
            if comment_id:
                return comment_id
    return ""


def _discard_comment(api: Call, issue: str, receipt: tuple[Any, str, str]) -> bool:
    """Best-effort removal of a pre-release note after a failed resolution."""
    response, request_id, marker_text = receipt
    comment_id = _response_comment_id(response) or _find_comment_id(
        api, issue, request_id, marker_text
    )
    if not comment_id:
        return False
    try:
        api(f"/api/issues/{issue}/comments/{comment_id}", None, "DELETE")
    except Exception:
        return False
    return True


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
        rows = api(f"/api/issues/{issue}/comments") or []
    except Exception:
        return None
    by_run = {str(row.get("id")): row for row in runs if row.get("id")}
    records: list[ReleaseRecord] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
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
    api: Call,
    issue: str,
    run_id: str,
    reset: datetime,
    runs: list[Mapping[str, Any]],
) -> str | None:
    """Enforce one release per run, a later reset on re-hold, and the cap."""
    records = _release_records(api, issue, runs)
    if records is None:
        return "held:history-unknown"
    by_run = {record.run_id: record for record in records}
    if run_id in by_run:
        return "already-restored"
    if len(by_run) >= MAX_RELEASES:
        return "held:owner-review"
    if not by_run:
        return None
    if any(record.reset is None for record in by_run.values()):
        return "held:history-unknown"
    previous_resets = [
        record.reset for record in by_run.values() if record.reset is not None
    ]
    if reset <= max(previous_resets):
        return "held:awaiting-next-reset"
    return None


def _release_one(  # noqa: C901, PLR0912 -- fail-closed recovery checks
    api: Call,
    reconciler: Call,
    run: Mapping[str, Any],
    runs: list[Mapping[str, Any]],
    agents: Mapping[str, Mapping[str, Any]],
) -> str:
    issue_id = limits.issue_id(run)
    run_id = str(run.get("id") or "")
    if not issue_id or not run_id:
        return "held:missing-issue"
    if _latest_run(runs, issue_id).get("id") != run_id:  # type: ignore[union-attr]
        return "held:newer-run"
    try:
        issue = _with_execution(api, api(f"/api/issues/{issue_id}") or {})
    except Exception:
        return "held:read-failed"
    if not isinstance(issue, Mapping) or issue.get("status") in {"done", "cancelled"}:
        return "held:issue-state"
    if issue.get("activeRun") or issue.get("assigneeUserId"):
        return "held:live-or-owner"
    execution_run = issue.get("executionRunId")
    if execution_run and str(execution_run) != run_id:
        return "held:newer-run"
    assignee = issue.get("assigneeAgentId")
    if assignee and run.get("agentId") and str(assignee) != str(run["agentId"]):
        return "held:reassigned"
    action = _action_for(issue, api)
    if not _matches_hold(issue, action, run):
        return "held:other-blocker"
    hit = limits.classify_run(run)
    if hit is None or hit.reset is None:
        return "held:not-due"
    guard = _history_guard(api, issue_id, run_id, hit.reset, runs)
    if guard:
        return guard
    if not _ready(agents.get(str(run.get("agentId") or ""))):
        return "held:agent-not-ready"
    try:
        receipt = _comment(reconciler, issue_id, run_id, hit.reset, False)
    except Exception:
        return "held:comment-failed"
    try:
        reconciler(
            f"/api/issues/{issue_id}/recovery-actions/resolve",
            _payload(issue, action, run),
            "POST",
        )
    except ClientError as error:
        _discard_comment(reconciler, issue_id, receipt)
        if error.status == 403:
            return "held:board-only"
        return "held:resolve-failed"
    except Exception:
        _discard_comment(reconciler, issue_id, receipt)
        return "held:resolve-failed"
    try:
        fresh = _with_execution(api, api(f"/api/issues/{issue_id}") or {})
    except Exception:
        return "released:unverified"
    if not isinstance(fresh, Mapping) or not _hold_clear(fresh, api, run_id):
        _discard_comment(reconciler, issue_id, receipt)
        return "held:still-held"
    if fresh.get("activeRun") or fresh.get("assigneeUserId"):
        return "released:not-ready"
    try:
        _resume_comment(reconciler, issue_id, run_id, hit.reset)
    except Exception:
        return "released:resume-failed"
    return "released:mixed"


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
