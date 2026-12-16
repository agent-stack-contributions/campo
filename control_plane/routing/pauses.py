"""Health-aware auto-pause and auto-resume for pooled agents.

Two kinds of trouble take a member out of the pool for a while, and this module
writes the pause that Paperclip enforces and clears it when the trouble passes:

* a provider usage limit, read from the agent's error text, pauses the member
  with a `quota` reason and the window's reset time;
* an unreachable local model endpoint pauses the members bound to it with a
  `model_unavailable` reason, and resumes them once the endpoint answers again.

A member a person paused (`manual`) is never touched. The pause lives in the
agent's Paperclip metadata, so it survives a restart like the rest of the
routing ledger. Pausing calls the native pause endpoint before the metadata
PATCH and rolls the pause back if the PATCH fails, so a member is never left
paused without the reason and time that let it resume.
"""

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from control_plane.routing import availability

Call = Callable[..., Any]

MODEL = availability.MODEL
# The pause-reason keys live here now; `availability` re-exports them lazily so
# the two modules do not form an import cycle.
PAUSE_REASON = "campoPauseReason"  # "quota", "manual", or "model_unavailable"
RESUMES_AT = "campoResumesAt"  # ISO timestamp the quota window resets
QUOTA = "quota"
MANUAL = "manual"
MODEL_UNAVAILABLE = "model_unavailable"
# The structured usage-limit payload a provider writes into the error text.
# Providers emit `resets_at` as 10-digit Unix seconds (2001..2286) or 13-digit
# Unix milliseconds; reject other lengths so malformed/millisecond values never
# pause an agent into the far future.
USAGE_LIMIT = re.compile(r'"type"\s*:\s*"usage_limit_reached"', re.IGNORECASE)
RESETS_AT = re.compile(r'"resets_at"\s*:\s*(\d{10,13})(?!\d)')
# Paperclip statuses paused when a local endpoint goes down: `running` members
# fail on their next model call anyway and `error` members would retry against
# the dead endpoint. Trade-off: pausing a `running` member cancels its in-flight
# run; retest live Paperclip pause/resume of a running agent and
# `tests/test_model_health_availability.py` before changing this set.
ACTIVE = ("idle", "running", "error")
# Paperclip transitions `lifecycleState` asynchronously across `POST /pause` and
# `POST /resume` (`pausing` -> `paused`, `resuming` -> `verifying` -> `ready`).
# Calling `POST /resume` while an agent is still `pausing` (or already
# `resuming`/`verifying`) can leave it stuck in `status="paused",
# lifecycleState="pausing", pauseReason=None`. Defer resume to the next tick
# once Paperclip settles; retest live Paperclip pause/resume and
# `tests/test_model_health_availability.py` before changing this set.
TRANSITIONAL_LIFECYCLE = ("pausing", "resuming", "verifying")


@dataclass(frozen=True)
class QuotaPause:
    """A member that should be paused for a timed quota window."""

    agent: str
    resumes_at: datetime
    reason: str  # "quota"


def parse_resets_at(text: str) -> datetime | None:
    """The `resets_at` unix time in a usage-limit error payload, or None.

    Only a structured `usage_limit_reached` payload with a numeric `resets_at`
    counts. A bare number anywhere else is ignored so an unrelated error that
    happens to contain digits is not taken for a quota reset.
    """
    if not USAGE_LIMIT.search(text):
        return None
    found = RESETS_AT.search(text)
    if not found:
        return None
    digits = found[1]
    if len(digits) not in (10, 13):
        return None
    seconds = int(digits) / 1000.0 if len(digits) == 13 else float(int(digits))
    try:
        return datetime.fromtimestamp(seconds, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def pause_reason(agent: Mapping[str, Any]) -> str:
    """The persisted pause reason, or "" when the member is not paused."""
    reason = (agent.get("metadata") or {}).get(PAUSE_REASON)
    return reason if reason in (QUOTA, MANUAL, MODEL_UNAVAILABLE) else ""


def resumes_at(agent: Mapping[str, Any]) -> datetime | None:
    """When a quota-paused member may resume, or None if it carries no time."""
    return availability.moment((agent.get("metadata") or {}).get(RESUMES_AT))


def quota_pauses(
    agents: Iterable[Mapping[str, Any]], now: datetime
) -> list[QuotaPause]:
    """The error members that hit a timed usage-limit window this tick.

    A member that is already paused (for any reason) is left alone: only a
    running member with a fresh usage-limit error is a candidate. The reset
    time comes from the structured payload; without one the member is not
    auto-paused, because the router's quota-group cooldown already covers an
    unknown reset.
    """
    out: list[QuotaPause] = []
    for agent in agents:
        if agent.get("status") != "error":
            continue  # only a member Paperclip has stopped on an error
        if agent.get("pausedAt") or pause_reason(agent):
            continue  # already paused, by a person or a past quota window
        error = agent.get("errorReason")
        if not isinstance(error, str):
            continue
        when = parse_resets_at(error)
        if when is not None and when > now:
            out.append(QuotaPause(str(agent["id"]), when, QUOTA))
    return out


def due_resumes(agents: Iterable[Mapping[str, Any]], now: datetime) -> list[str]:
    """The quota-paused members whose window has reset and may resume now.

    A manually paused member is never resumed, whatever its metadata says.
    """
    out: list[str] = []
    for agent in agents:
        if (
            pause_reason(agent) != QUOTA
            or agent.get("status") not in {"paused"}
            or agent.get("lifecycleState") in TRANSITIONAL_LIFECYCLE
        ):
            continue
        when = resumes_at(agent)
        if when is not None and now >= when:
            out.append(str(agent["id"]))
    return out


def model_pauses(
    agents: Iterable[Mapping[str, Any]],
    local: Mapping[str, str],
    probe: Callable[[str], bool],
) -> list[str]:
    """The active members whose local model endpoint did not answer.

    Each endpoint is probed at most once per call. A member already paused for
    any reason is left alone, so only an active member bound to a down endpoint
    is a candidate.
    """
    down: dict[str, bool] = {}
    out: list[str] = []
    for agent in agents:
        if agent.get("pausedAt") or agent.get("status") not in ACTIVE:
            continue
        if pause_reason(agent):
            continue
        model = (agent.get("metadata") or {}).get(MODEL)
        url = local.get(model) if isinstance(model, str) else None
        if url is None:
            continue
        if url not in down:
            down[url] = not probe(url)
        if down[url]:
            out.append(str(agent["id"]))
    return out


def model_resumes(
    agents: Iterable[Mapping[str, Any]],
    local: Mapping[str, str],
    probe: Callable[[str], bool],
) -> list[str]:
    """The model-paused members whose local endpoint answers healthy again.

    A member paused for a quota window or by a person is never resumed here.
    """
    up: dict[str, bool] = {}
    out: list[str] = []
    for agent in agents:
        if (
            pause_reason(agent) != MODEL_UNAVAILABLE
            or agent.get("status") != "paused"
            or agent.get("lifecycleState") in TRANSITIONAL_LIFECYCLE
        ):
            continue
        model = (agent.get("metadata") or {}).get(MODEL)
        url = local.get(model) if isinstance(model, str) else None
        if url is None:
            continue
        if url not in up:
            up[url] = probe(url)
        if up[url]:
            out.append(str(agent["id"]))
    return out


def reconcile_pauses(
    api: Call,
    agents: Sequence[Mapping[str, Any]],
    now: datetime,
    local: Mapping[str, str] | None = None,
    probe: Callable[[str], bool] | None = None,
) -> dict[str, str]:
    """Pause members in trouble and resume those whose trouble has passed.

    Returns a map of agent id to the action taken ("paused" or "resumed").
    A quota pause writes `pause_reason = "quota"` and `resumes_at`; a local
    model outage writes `pause_reason = "model_unavailable"`. Resuming clears
    both keys. A manual pause is never changed. When `local` and `probe` are
    given, unreachable local endpoints pause and recover-resume their members
    too. One member's failure is reported under its id and does not stop the
    others.
    """
    done: dict[str, str] = {}
    by_id = {str(agent["id"]): agent for agent in agents}
    cached_probe: Callable[[str], bool] | None = None
    if local is not None and probe is not None:
        seen: dict[str, bool] = {}

        def _cached(url: str) -> bool:
            if url not in seen:
                seen[url] = probe(url)
            return seen[url]

        cached_probe = _cached
    for pause in quota_pauses(agents, now):
        _apply(api, by_id, pause.agent, done, "pause", pause.resumes_at)
    if local is not None and cached_probe is not None:
        for who in model_pauses(agents, local, cached_probe):
            _apply(api, by_id, who, done, "pause", None)
    for who in due_resumes(agents, now):
        _apply(api, by_id, who, done, "resume", None)
    if local is not None and cached_probe is not None:
        for who in model_resumes(agents, local, cached_probe):
            _apply(api, by_id, who, done, "resume", None)
    return done


def _apply(  # noqa: PLR0913 -- the shared inputs plus one action
    api: Call,
    by_id: Mapping[str, Mapping[str, Any]],
    who: str,
    done: dict[str, str],
    action: str,
    when: datetime | None,
) -> None:
    if who in done:
        return
    try:
        if action == "pause":
            _write_pause(api, by_id[who], when)
        else:
            _clear_pause(api, by_id[who])
        done[who] = action + "d"
    except Exception as error:  # reported per member; the others still run
        done[who] = f"failed: {error}"


def _write_pause(api: Call, agent: Mapping[str, Any], when: datetime | None) -> None:
    # Call pause first so a failed pause leaves metadata untouched; if the
    # subsequent metadata PATCH fails, undo the pause via resume so the agent
    # is not stranded paused without the reason (and time) that resume it.
    api(f"/api/agents/{agent['id']}/pause", method="POST")
    metadata = dict(agent.get("metadata") or {})
    metadata[PAUSE_REASON] = QUOTA if when is not None else MODEL_UNAVAILABLE
    if when is not None:
        metadata[RESUMES_AT] = when.isoformat().replace("+00:00", "Z")
    else:
        metadata.pop(RESUMES_AT, None)
    try:
        api(f"/api/agents/{agent['id']}", {"metadata": metadata}, "PATCH")
    except Exception:
        with suppress(Exception):
            api(f"/api/agents/{agent['id']}/resume", method="POST")
        raise


def _clear_pause(api: Call, agent: Mapping[str, Any]) -> None:
    # Call resume first so a failed endpoint call leaves metadata intact and the
    # next tick retries the resume.
    api(f"/api/agents/{agent['id']}/resume", method="POST")
    metadata = dict(agent.get("metadata") or {})
    metadata.pop(PAUSE_REASON, None)
    metadata.pop(RESUMES_AT, None)
    api(f"/api/agents/{agent['id']}", {"metadata": metadata}, "PATCH")
