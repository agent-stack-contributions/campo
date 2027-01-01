"""Prompt templates, state serialization, and offline replay for roundtables."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict
from typing import Any

from control_plane.discussions.moderator import (
    ModeratorBackend,
    ModeratorOutcome,
    ModeratorRequest,
)
from control_plane.discussions.protocol import (
    ModeratorDecision,
    ParticipantInfo,
    RoundtableSpec,
    TranscriptEntry,
    enforce_bounds,
)

SYNTHESIS_HEADINGS = (
    "1. **Agreed direction**",
    "2. **Dissenting and unresolved views**",
    "3. **Key untested hypotheses**",
    "4. **Cheapest next test or research step**",
)
IDEATE_BRIEF = (
    "Keep 3-4 distinct high-upside opportunities alive, not variants of one idea. "
    "For each, describe the product, target buyer, market and competition, how the "
    "team's technical skills give it an edge, realistic commercial upside and its "
    "assumptions, key unknowns, and a concrete demo or prototype to show the buyer. "
    "Label guesses and missing evidence. Do not pick a winner.\n"
)
IDEATE_HEADINGS = (
    "1. **Product opportunities and buyers**",
    "2. **Market, competition and technical advantage**",
    "3. **Commercial upside, unknowns and dissent**",
    "4. **Demos to show buyers**",
)
OVERRIDE_MESSAGES: dict[str, tuple[str, str]] = {
    "stop": ("Roundtable stopped by operator.", "stopped"),
    "pause": (
        "Roundtable paused by operator. Reply `resume` or `wrap up` to continue.",
        "paused",
    ),
    "wrap_up": (
        "Wrapping up at operator request — moving to final synthesis.",
        "synthesizing",
    ),
}


def build_initial_state(spec: RoundtableSpec, meta: dict[str, Any]) -> dict[str, Any]:
    """Construct the initial `state.json` snapshot for a new roundtable."""
    return {
        "discussion_id": meta["discussion_id"],
        "stream": meta["stream"],
        "topic": meta["topic"],
        "opening_prompt": meta["opening_prompt"],
        "spec": serialize_spec(spec),
        "phase": "round_one",
        "completed_rounds": 0,
        "completed_turns": 0,
        "last_speaker": None,
        "last_message_id": meta.get("trigger_message_id") or 0,
        "transcript": [],
        "created_at": meta["created_at"],
    }


def _fallback_synthesis(mode: str = "explore") -> str:
    if mode == "ideate":
        return "\n\n".join(
            f"{heading}\nIncomplete. Review the transcript and rerun synthesis."
            for heading in IDEATE_HEADINGS
        )
    return (
        "1. **Agreed direction**\nIncomplete — synthesis run returned no text.\n\n"
        "2. **Dissenting and unresolved views**\nSee transcript above.\n\n"
        "3. **Key untested hypotheses**\nSee transcript above.\n\n"
        "4. **Cheapest next test or research step**\nReview transcript and rerun."
    )


def format_transcript(entries: Sequence[TranscriptEntry]) -> str:
    """Format transcript entries cleanly for LLM turn prompts."""
    lines: list[str] = []
    for entry in entries:
        lines.append(
            f"[Turn {entry.turn_index} | {entry.phase}] {entry.speaker_name}: "
            f"{entry.text}"
        )
    return "\n\n".join(lines)


def round_one_prompt(stream: str, topic: str, opening_prompt: str, mode: str) -> str:
    """Build the blind Phase 1 opening prompt (no peer drafts included)."""
    task = (
        IDEATE_BRIEF
        if mode == "ideate"
        else (
            "1. State your initial position clearly.\n"
            "2. Name your core assumption.\n"
            "3. Name the biggest uncertainty or risk.\n"
        )
    )
    return (
        f"You are joining Phase 1 (blind opening round) of a moderated `{mode}` "
        f"roundtable in Zulip `#{stream} > {topic}`.\n\n"
        f"Opening question:\n{opening_prompt}\n\n"
        "Respond independently without waiting for teammates:\n"
        f"{task}"
        "Keep it focused and substantive. Do not use Zulip `@**Name**` mentions."
    )


def round_two_prompt(request: ModeratorRequest, nudge: str) -> str:
    """Build a sequential Phase 2 prompt with private moderator steering."""
    return (
        f"You are taking the next turn in a moderated roundtable in Zulip "
        f"`#{request.stream} > {request.topic}`.\n\n"
        f"Opening question:\n{request.opening_prompt}\n\n"
        f"Private moderator steering (do not repeat verbatim):\n{nudge}\n\n"
        f"Transcript so far:\n{format_transcript(request.transcript)}\n\n"
        f"{IDEATE_BRIEF if request.spec.mode == 'ideate' else ''}"
        "Challenge weak assumptions with evidence or concrete trade-offs. Do not post "
        "pure agreement without adding new evidence, a risk, or an objection. Do not "
        "use Zulip `@**Name**` mentions; refer to teammates by plain name."
    )


def synthesis_prompt(
    stream: str,
    topic: str,
    opening_prompt: str,
    transcript: Sequence[TranscriptEntry],
    mode: str = "explore",
) -> str:
    """Build the mandatory four-section Phase 3 closing synthesis prompt."""
    headings = "\n".join(IDEATE_HEADINGS if mode == "ideate" else SYNTHESIS_HEADINGS)
    task = ""
    if mode == "ideate":
        task = IDEATE_BRIEF + "Use the same opportunity names in all four sections.\n"
    return (
        f"Write the mandatory closing synthesis for the moderated roundtable in Zulip "
        f"`#{stream} > {topic}`.\n\n"
        f"Opening question:\n{opening_prompt}\n\n"
        f"Full transcript:\n{format_transcript(transcript)}\n\n"
        f"{task}Include these four exact sections:\n{headings}\n\n"
        "Preserve minority and dissenting views faithfully. Do not use Zulip "
        "`@**Name**` mentions."
    )


def serialize_transcript(entries: Sequence[TranscriptEntry]) -> list[dict[str, Any]]:
    """Serialize transcript entries for `state.json` and `turns.jsonl`."""
    return [asdict(entry) for entry in entries]


def deserialize_transcript(rows: Sequence[dict[str, Any]]) -> list[TranscriptEntry]:
    """Reconstruct transcript entries from persisted JSON dictionaries."""
    return [
        TranscriptEntry(
            turn_index=int(row["turn_index"]),
            phase=str(row["phase"]),
            speaker_id=str(row["speaker_id"]),
            speaker_name=str(row["speaker_name"]),
            is_human=bool(row.get("is_human", False)),
            text=str(row["text"]),
            message_id=(
                int(row["message_id"]) if row.get("message_id") is not None else None
            ),
        )
        for row in rows
    ]


def serialize_spec(spec: RoundtableSpec) -> dict[str, Any]:
    """Serialize a `RoundtableSpec` for JSON storage."""
    return {
        "mode": spec.mode,
        "participants": list(spec.participants),
        "min_rounds": spec.min_rounds,
        "max_turns": spec.max_turns,
        "round_one_timeout_seconds": spec.round_one_timeout_seconds,
        "synthesizer": spec.synthesizer,
        "issue_ref": spec.issue_ref,
    }


def deserialize_spec(data: dict[str, Any]) -> RoundtableSpec:
    """Reconstruct a `RoundtableSpec` from persisted JSON."""
    return RoundtableSpec(
        mode=str(data["mode"]),
        participants=tuple(str(pid) for pid in data["participants"]),
        min_rounds=int(data["min_rounds"]),
        max_turns=int(data["max_turns"]),
        round_one_timeout_seconds=int(data["round_one_timeout_seconds"]),
        synthesizer=str(data["synthesizer"]),
        issue_ref=(
            str(data["issue_ref"]) if data.get("issue_ref") is not None else None
        ),
    )


def build_turn_log(
    phase: str,
    speaker_id: str,
    res: Any,
    timestamp: str,
) -> dict[str, Any]:
    """Format one participant turn event for `turns.jsonl`."""
    return {
        "event": "turn",
        "phase": phase,
        "speaker_id": speaker_id,
        "status": res.status,
        "run_id": res.run_id,
        "duration_ms": res.duration_ms,
        "usage": res.usage,
        "error": res.error,
        "timestamp": timestamp,
    }


def build_decision_log(
    request: ModeratorRequest,
    outcome: ModeratorOutcome,
    enforced: ModeratorDecision,
    timestamp: str,
) -> dict[str, Any]:
    """Format one moderator decision event for replayable `turns.jsonl` storage."""
    return {
        "event": "moderator_decision",
        "timestamp": timestamp,
        "request": {
            "stream": request.stream,
            "topic": request.topic,
            "opening_prompt": request.opening_prompt,
            "spec": serialize_spec(request.spec),
            "participants": [asdict(p) for p in request.participants],
            "transcript": serialize_transcript(request.transcript),
            "completed_rounds": request.completed_rounds,
            "completed_turns": request.completed_turns,
            "last_speaker": request.last_speaker,
        },
        "raw_decision": asdict(outcome.decision),
        "enforced_decision": asdict(enforced),
        "backend_name": outcome.backend_name,
        "model_name": outcome.model_name,
        "latency_ms": outcome.latency_ms,
        "usage": outcome.usage,
        "fallback_used": outcome.fallback_used,
        "error": outcome.error,
    }


def replay_discussion(
    turn_logs: Sequence[dict[str, Any]], moderator: ModeratorBackend
) -> dict[str, Any]:
    """Replay logged moderator decisions against an alternative backend (e.g. Jev)."""
    total = 0
    action_matches = 0
    speaker_matches = 0
    total_latency_ms = 0
    fallbacks = 0
    rows: list[dict[str, Any]] = []
    for entry in turn_logs:
        if entry.get("event") != "moderator_decision":
            continue
        req_data = entry["request"]
        request = ModeratorRequest(
            stream=str(req_data["stream"]),
            topic=str(req_data["topic"]),
            opening_prompt=str(req_data["opening_prompt"]),
            spec=deserialize_spec(req_data["spec"]),
            participants=[ParticipantInfo(**p) for p in req_data["participants"]],
            transcript=deserialize_transcript(req_data["transcript"]),
            completed_rounds=int(req_data["completed_rounds"]),
            completed_turns=int(req_data["completed_turns"]),
            last_speaker=(
                str(req_data["last_speaker"]) if req_data.get("last_speaker") else None
            ),
        )
        outcome = moderator.decide(request)
        enforced = enforce_bounds(
            outcome.decision,
            completed_rounds=request.completed_rounds,
            completed_turns=request.completed_turns,
            spec=request.spec,
            last_speaker=request.last_speaker,
        )
        orig = entry["enforced_decision"]
        orig_top = (orig.get("speaker_ranking") or [None])[0]
        new_top = (enforced.speaker_ranking or (None,))[0]
        total += 1
        action_matches += int(enforced.action == orig["action"])
        speaker_matches += int(new_top == orig_top)
        total_latency_ms += outcome.latency_ms
        fallbacks += int(outcome.fallback_used)
        rows.append(
            {
                "completed_turns": request.completed_turns,
                "original_action": orig["action"],
                "replay_action": enforced.action,
                "original_speaker": orig_top,
                "replay_speaker": new_top,
                "latency_ms": outcome.latency_ms,
                "fallback_used": outcome.fallback_used,
            }
        )
    return {
        "decisions_replayed": total,
        "action_agreement_rate": (action_matches / total) if total else 0.0,
        "top_speaker_agreement_rate": (speaker_matches / total) if total else 0.0,
        "mean_latency_ms": (total_latency_ms / total) if total else 0.0,
        "fallback_count": fallbacks,
        "comparisons": rows,
    }
