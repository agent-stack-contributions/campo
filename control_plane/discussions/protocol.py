"""Protocol types, trigger parsing, human overrides, and deterministic bounds.

All turn-budget, minimum-round, mention-sanitization, and hybrid visibility
rules live here so both the live runner and offline moderator replays share
the exact same deterministic guardrails.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace

ACTIVE_DISCUSSION_MODES = ("explore", "red_team", "converge", "ideate")
DISCUSSION_MODES = ("handoff", *ACTIVE_DISCUSSION_MODES)
MODERATOR_ACTIONS = (
    "next_speaker",
    "challenge",
    "pivot_topic",
    "request_research",
    "close_and_synthesize",
)
VISIBLE_ACTIONS = frozenset(
    {"challenge", "pivot_topic", "request_research", "close_and_synthesize"}
)

# Routine engineering and PR threads stay in fast `@mention` handoff mode unless
# a human or lead explicitly starts a moderated roundtable.
DEFAULT_MODE = "handoff"
# Two full cross-examination rounds force assumptions to face pushback before
# synthesis is permitted, while 12 total turns (hard cap 20) prevents runaway
# token spend on open-ended strategy debates. Retest average debate quality and
# subscription usage before raising these defaults.
DEFAULT_MIN_ROUNDS = 2
DEFAULT_MAX_TURNS = 12
DEFAULT_HARD_MAX_TURNS = 20
MIN_HARD_MAX_TURNS = 3
# 60 turns covers multi-round debates for larger teams (~10 participants x 5 rounds
# plus synthesis) while bounding worst-case token spend and watcher runtime if a host
# raises hard_max_turns above the default 20. Retest tests/test_discussions_protocol.py
# and tests/test_host_discussions.py before widening or narrowing this ceiling.
MAX_HARD_MAX_TURNS = 60
# Three minutes bounds the parallel blind opening round so one slow or stalled
# gateway cannot block the entire team from entering cross-examination.
DEFAULT_ROUND_ONE_TIMEOUT_SECONDS = 180
# Five minutes leaves headroom for sequential turns that call MCP tools (such as
# Google Drive or web search) while bounding how long one stalled gateway can block
# the watcher and delay human overrides. Lowering risks cutting off legitimate
# tool-heavy turns; raising delays pause/stop handling. Retest against live
# tool-using Hermes runs before changing this default.
DEFAULT_TURN_TIMEOUT_SECONDS = 300
MIN_PARTICIPANTS = 2
MODERATOR_LABEL = "[Moderator]"

_TRIGGER_RE = re.compile(r"\[roundtable(?:\s+([^\]]*))?\]", re.IGNORECASE)
_KV_RE = re.compile(r"([A-Za-z_]+)=([^\s\]]+)")
_OVERRIDE_MAP: dict[str, str] = {
    "stop": "stop",
    "pause": "pause",
    "resume": "resume",
    "continue": "resume",
    "wrap up": "wrap_up",
    "wrap-up": "wrap_up",
    "wrapup": "wrap_up",
    "conclude": "wrap_up",
    "synthesize": "wrap_up",
}
_OVERRIDE_PREFIX_RE = re.compile(
    r"^(?:/|moderator\s*:\s*)(.+)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParticipantInfo:
    """Identity metadata for a Zulip-enabled Hermes participant."""

    id: str
    name: str
    role: str
    zulip_email: str


@dataclass(frozen=True)
class RoundtablePolicy:
    """Host-level default and ceiling values for moderated roundtables."""

    default_mode: str = DEFAULT_MODE
    default_min_rounds: int = DEFAULT_MIN_ROUNDS
    default_max_turns: int = DEFAULT_MAX_TURNS
    hard_max_turns: int = DEFAULT_HARD_MAX_TURNS
    round_one_timeout_seconds: int = DEFAULT_ROUND_ONE_TIMEOUT_SECONDS
    turn_timeout_seconds: int = DEFAULT_TURN_TIMEOUT_SECONDS


@dataclass(frozen=True)
class RoundtableSpec:  # pylint: disable=too-many-instance-attributes
    """Resolved per-conversation settings for one roundtable discussion."""

    mode: str
    participants: tuple[str, ...]
    min_rounds: int
    max_turns: int
    round_one_timeout_seconds: int
    synthesizer: str
    issue_ref: str | None = None


@dataclass(frozen=True)
class TranscriptEntry:
    """One published message recorded in the discussion transcript."""

    turn_index: int
    phase: str
    speaker_id: str
    speaker_name: str
    is_human: bool
    text: str
    message_id: int | None = None


@dataclass(frozen=True)
class ModeratorDecision:
    """Structured next-step decision returned by a swappable moderator backend."""

    action: str
    speaker_ranking: tuple[str, ...]
    private_nudge: str
    visible_steering: str | None
    reasoning: str


def _lookup_participant(
    token: str, available: Sequence[ParticipantInfo]
) -> ParticipantInfo | None:
    needle = token.strip().lower()
    if not needle:
        return None
    for item in available:
        if needle in (item.id.lower(), item.name.lower(), item.zulip_email.lower()):
            return item
    return None


def _parse_int_opt(raw: str | None, fallback: int, label: str) -> int:
    if raw is None:
        return fallback
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"roundtable {label} must be an integer: {raw!r}") from exc


def resolve_participants(
    raw_names: Sequence[str] | None, available: Sequence[ParticipantInfo]
) -> tuple[str, ...]:
    """Resolve requested participant names/ids/emails to unique profile IDs."""
    if not raw_names:
        resolved = tuple(item.id for item in available)
    else:
        seen: set[str] = set()
        picked: list[str] = []
        for token in raw_names:
            found = _lookup_participant(token, available)
            if found is None:
                raise ValueError(f"unknown roundtable participant: {token!r}")
            if found.id not in seen:
                seen.add(found.id)
                picked.append(found.id)
        resolved = tuple(picked)
    if len(resolved) < MIN_PARTICIPANTS:
        raise ValueError(
            f"roundtable requires at least {MIN_PARTICIPANTS} participants"
        )
    return resolved


def pick_synthesizer(
    requested: str | None,
    participant_ids: tuple[str, ...],
    available: Sequence[ParticipantInfo],
) -> str:
    """Resolve the closing synthesizer, preferring the first lead participant."""
    if requested:
        found = _lookup_participant(requested, available)
        if found is None or found.id not in participant_ids:
            raise ValueError(
                f"roundtable synthesizer must be a participating agent: {requested!r}"
            )
        return found.id
    by_id = {item.id: item for item in available}
    for pid in participant_ids:
        if by_id[pid].role == "lead":
            return pid
    return participant_ids[0]


def build_roundtable_spec(
    *,
    mode: str,
    policy: RoundtablePolicy,
    available: Sequence[ParticipantInfo],
    params: dict[str, str] | None = None,
) -> RoundtableSpec:
    """Build a validated and policy-clamped `RoundtableSpec`."""
    cleaned_mode = mode.strip().lower()
    if cleaned_mode not in ACTIVE_DISCUSSION_MODES:
        raise ValueError(
            f"roundtable mode must be one of {', '.join(ACTIVE_DISCUSSION_MODES)}"
        )
    opts = params or {}
    raw_names = (
        [part for part in opts["participants"].split(",") if part.strip()]
        if "participants" in opts
        else None
    )
    participant_ids = resolve_participants(raw_names, available)
    raw_max = _parse_int_opt(
        opts.get("max_turns") or opts.get("maxturns"),
        policy.default_max_turns,
        "max_turns",
    )
    min_allowed_turns = len(participant_ids) + 1
    if min_allowed_turns > policy.hard_max_turns:
        raise ValueError(
            f"roundtable with {len(participant_ids)} participants requires at least "
            f"{min_allowed_turns} turns, exceeding hard_max_turns={policy.hard_max_turns}"
        )
    max_turns = max(min_allowed_turns, min(raw_max, policy.hard_max_turns))
    raw_min_rounds = _parse_int_opt(
        opts.get("min_rounds") or opts.get("minrounds"),
        policy.default_min_rounds,
        "min_rounds",
    )
    # Reserve the final turn for mandatory synthesis and cap min_rounds by whole
    # rounds (not raw turns) so min_rounds is always achievable inside max_turns.
    max_feasible_rounds = max(1, (max_turns - 1) // len(participant_ids))
    min_rounds = max(1, min(raw_min_rounds, max_feasible_rounds))
    synthesizer = pick_synthesizer(opts.get("synthesizer"), participant_ids, available)
    issue_ref = opts.get("issue") or None
    return RoundtableSpec(
        mode=cleaned_mode,
        participants=participant_ids,
        min_rounds=min_rounds,
        max_turns=max_turns,
        round_one_timeout_seconds=policy.round_one_timeout_seconds,
        synthesizer=synthesizer,
        issue_ref=issue_ref,
    )


def parse_roundtable_trigger(
    content: str,
    *,
    policy: RoundtablePolicy,
    available: Sequence[ParticipantInfo],
) -> RoundtableSpec | None:
    """Parse a `[roundtable ...]` opening directive from a Zulip message.

    Returns `None` when no directive is present or when `mode=handoff` keeps
    the thread in normal operational handoff mode.
    """
    match = _TRIGGER_RE.search(content)
    if match is None:
        return None
    raw_args = match.group(1) or ""
    params = {k.lower(): v.strip() for k, v in _KV_RE.findall(raw_args)}
    mode = params.get("mode", policy.default_mode).strip().lower()
    if mode == "handoff":
        return None
    return build_roundtable_spec(
        mode=mode, policy=policy, available=available, params=params
    )


def detect_human_override(content: str) -> str | None:
    """Detect an explicit operator control command (`stop`, `pause`, `wrap up`).

    Requires either a standalone short message, a leading `/`, or a
    `moderator:` prefix so ordinary prose containing words like "stop" never
    interrupts an active roundtable.
    """
    cleaned = content.strip()
    if not cleaned:
        return None
    prefix_match = _OVERRIDE_PREFIX_RE.match(cleaned)
    candidate = prefix_match.group(1) if prefix_match else cleaned
    normalized = " ".join(candidate.lower().rstrip(".!").split())
    return _OVERRIDE_MAP.get(normalized)


def sanitize_bot_mentions(text: str, bot_names: Sequence[str]) -> str:
    """Neutralize Zulip `@**Name**` mentions for known bots during roundtables.

    Paperclip's passive Zulip listener ignores unmentioned bot messages but wakes
    any mentioned peer bot. Converting mention syntax to plain bold keeps names
    readable while preventing duplicate wakes during a moderated roundtable.
    """
    sanitized = text
    for name in bot_names:
        escaped = re.escape(name.strip())
        if not escaped:
            continue
        pattern = re.compile(rf"@_?\*\*{escaped}(?:\|\d+)?\*\*", re.IGNORECASE)
        sanitized = pattern.sub(f"**{name.strip()}**", sanitized)
    return sanitized


def _normalize_ranking(
    ranking: Sequence[str],
    participants: tuple[str, ...],
    last_speaker: str | None,
    *,
    allow_repeat: bool,
) -> tuple[str, ...]:
    valid = set(participants)
    ordered: list[str] = []
    for pid in ranking:
        if pid in valid and pid not in ordered:
            ordered.append(pid)
    for pid in participants:
        if pid not in ordered:
            ordered.append(pid)
    if (
        not allow_repeat
        and last_speaker is not None
        and len(ordered) > 1
        and ordered[0] == last_speaker
    ):
        ordered = [*ordered[1:], ordered[0]]
    return tuple(ordered)


def enforce_bounds(
    decision: ModeratorDecision,
    *,
    completed_rounds: int,
    completed_turns: int,
    spec: RoundtableSpec,
    last_speaker: str | None,
) -> ModeratorDecision:
    """Apply deterministic turn-limit, min-round, and visibility guardrails."""
    action = decision.action if decision.action in MODERATOR_ACTIONS else "next_speaker"
    ranking = _normalize_ranking(
        decision.speaker_ranking,
        spec.participants,
        last_speaker,
        allow_repeat=(action == "close_and_synthesize"),
    )
    visible = (decision.visible_steering or "").strip() or None
    nudge = decision.private_nudge.strip()

    # Reserve the final turn before max_turns for clean synthesis so no debate
    # ever stops mid-sentence without recording decisions and minority views.
    if completed_turns >= spec.max_turns - 1:
        synth_first = (
            spec.synthesizer,
            *(pid for pid in ranking if pid != spec.synthesizer),
        )
        return ModeratorDecision(
            action="close_and_synthesize",
            speaker_ranking=synth_first,
            private_nudge=(
                "Write the closing four-section synthesis covering agreed direction, "
                "dissenting views, untested hypotheses, and the cheapest next test."
            ),
            visible_steering=(
                visible
                if action == "close_and_synthesize" and visible
                else "Turn budget reached — moving to the closing synthesis so dissent "
                "and open hypotheses are captured cleanly."
            ),
            reasoning=f"{decision.reasoning} [forced close at max_turns={spec.max_turns}]".strip(),
        )

    if action == "close_and_synthesize" and completed_rounds < spec.min_rounds:
        non_repeat = _normalize_ranking(
            ranking, spec.participants, last_speaker, allow_repeat=False
        )
        return ModeratorDecision(
            action="challenge",
            speaker_ranking=non_repeat,
            private_nudge=(
                nudge
                or "Challenge the strongest unverified assumption in the emerging view "
                "before the group converges."
            ),
            visible_steering=(
                f"Hold before closing: only {completed_rounds} of {spec.min_rounds} "
                "minimum rounds are complete. Stress-test the key assumption first."
            ),
            reasoning=(
                f"{decision.reasoning} [premature close blocked: "
                f"{completed_rounds}/{spec.min_rounds} rounds]"
            ).strip(),
        )

    if action == "next_speaker":
        return replace(
            decision,
            action="next_speaker",
            speaker_ranking=ranking,
            private_nudge=nudge
            or "Respond directly to teammates' strongest points and add new evidence or a trade-off.",
            visible_steering=None,
        )

    default_visible = {
        "challenge": "Challenging the emerging view — let's examine the strongest objection before converging.",
        "pivot_topic": "Shifting focus to the next unresolved question.",
        "request_research": "Pausing claims until we check evidence from docs, code, or sources.",
        "close_and_synthesize": "Enough cross-examination — moving to the closing synthesis.",
    }
    return replace(
        decision,
        action=action,
        speaker_ranking=ranking,
        private_nudge=nudge or default_visible[action],
        visible_steering=visible or default_visible[action],
    )
