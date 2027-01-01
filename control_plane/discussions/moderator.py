"""Swappable moderator backend interface and OpenAI-compatible adapter.

Starts with any fast, low-thinking full LLM reachable over `/v1/chat/completions`
(such as a connected Hermes profile gateway) and records structured decision
outcomes so specialized decision models like Jev can be replayed offline and
compared behind the exact same contract.
"""

from __future__ import annotations

import http.client
import json
import logging
import re
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from control_plane.discussions.protocol import (
    MODERATOR_ACTIONS,
    ModeratorDecision,
    ParticipantInfo,
    RoundtableSpec,
    TranscriptEntry,
)

# Keeps moderator prompts compact and fast on low-thinking models while still
# showing recent debate tension without hitting context limits.
MAX_TRANSCRIPT_ENTRIES = 18
MAX_ENTRY_CHARS = 900
# 500 output tokens leaves ample room for the five-field JSON decision object
# plus concise steering text while capping latency and cost per turn.
DEFAULT_MODERATOR_MAX_TOKENS = 500
DEFAULT_MODERATOR_TEMPERATURE = 0.2
logger = logging.getLogger(__name__)

# URL prefix of the tool-free route added by the `campo-moderator` Hermes plugin
# (`control_plane/host/hermes_plugins/campo_moderator`).
HERMES_LEAN_PREFIX = "/campo"

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)

MODERATOR_SYSTEM_PROMPT = """You are the floor controller moderating a multi-agent roundtable discussion.
Your job is to keep the debate sharp, balanced, grounded in evidence, and free of premature agreement.

Return ONLY a JSON object with these exact keys:
- "action": one of "next_speaker", "challenge", "pivot_topic", "request_research", "close_and_synthesize"
- "speaker_ranking": ordered array of participant IDs best suited to speak next
- "private_nudge": one concise sentence sent privately to the chosen speaker
- "visible_steering": null for "next_speaker"; one concise public note ONLY for "challenge", "pivot_topic", "request_research", or "close_and_synthesize"
- "reasoning": brief internal rationale logged for review and offline replay

Rules:
1. Prefer "next_speaker" with "visible_steering": null for routine turns so the thread stays natural and quiet.
2. Rotate domain-grounded pushback (feasibility/scope, buyer demand/distribution, clarity/positioning, usability) instead of repeating the same speaker.
3. Use "challenge" when agents agree too quickly without evidence or trade-offs.
4. Use "request_research" when a decisive claim needs checking in docs, code, or external sources.
5. Never choose "close_and_synthesize" before completed_rounds >= min_rounds unless a human asks to wrap up.
6. Keep visible_steering concise (1-2 sentences), never use Zulip `@**Name**` mentions, and never write placeholder chatter like "your turn".
7. In every mode, if arbitrary pass thresholds, invented probability tables or elaborate gate schedules displace the actual question, choose "pivot_topic". Name the neglected buyer or product question in visible_steering. Use private_nudge to ask for market evidence or a demo that shows how the product differs. Keep evidence-based constraints and process questions the operator actually asked for.
8. In ideate mode, keep 3-4 distinct high-upside opportunities alive. Ask for missing alternatives or demos rather than picking a winner."""


@dataclass(frozen=True)
class ModeratorRequest:  # pylint: disable=too-many-instance-attributes
    """Snapshot passed to a moderator backend on every turn transition."""

    stream: str
    topic: str
    opening_prompt: str
    spec: RoundtableSpec
    participants: Sequence[ParticipantInfo]
    transcript: Sequence[TranscriptEntry]
    completed_rounds: int
    completed_turns: int
    last_speaker: str | None


@dataclass(frozen=True)
class ModeratorOutcome:  # pylint: disable=too-many-instance-attributes
    """Decision plus telemetry persisted for offline replay comparison."""

    decision: ModeratorDecision
    backend_name: str
    model_name: str
    latency_ms: int
    usage: dict[str, Any]
    raw_response: str
    fallback_used: bool = False
    error: str | None = None


class ModeratorBackend(Protocol):
    """Contract implemented by fast-LLM and future decision-model moderators."""

    def decide(self, request: ModeratorRequest) -> ModeratorOutcome:
        """Choose the next moderation action and ranked speaker list."""


def fallback_decision(request: ModeratorRequest, reason: str) -> ModeratorDecision:
    """Return a deterministic round-robin decision when the backend fails."""
    ids = list(request.spec.participants)
    if request.last_speaker in ids and len(ids) > 1:
        start = (ids.index(request.last_speaker) + 1) % len(ids)
        ranked = tuple(ids[start:] + ids[:start])
    else:
        ranked = tuple(ids)
    return ModeratorDecision(
        action="next_speaker",
        speaker_ranking=ranked,
        private_nudge=(
            "Respond directly to the strongest prior point, test an assumption, "
            "and surface any missing evidence or trade-off."
        ),
        visible_steering=None,
        reasoning=f"deterministic fallback: {reason}",
    )


def _turn_excerpt(text: str) -> str:
    # Keep closing proposals and gates visible without growing the prompt budget.
    if len(text) <= MAX_ENTRY_CHARS:
        return text
    gap = " [...] "
    start = (MAX_ENTRY_CHARS - len(gap)) // 2
    end = MAX_ENTRY_CHARS - len(gap) - start
    return text[:start] + gap + text[-end:]


def _format_prompt(request: ModeratorRequest) -> str:
    recent = list(request.transcript)[-MAX_TRANSCRIPT_ENTRIES:]
    transcript_rows = [
        {
            "turn": entry.turn_index,
            "phase": entry.phase,
            "speaker_id": entry.speaker_id,
            "speaker_name": entry.speaker_name,
            "is_human": entry.is_human,
            "text": _turn_excerpt(entry.text),
        }
        for entry in recent
    ]
    payload = {
        "stream": request.stream,
        "topic": request.topic,
        "mode": request.spec.mode,
        "opening_prompt": request.opening_prompt[:MAX_ENTRY_CHARS],
        "completed_rounds": request.completed_rounds,
        "min_rounds": request.spec.min_rounds,
        "completed_turns": request.completed_turns,
        "max_turns": request.spec.max_turns,
        "last_speaker": request.last_speaker,
        "synthesizer": request.spec.synthesizer,
        "participants": [
            {"id": p.id, "name": p.name, "role": p.role} for p in request.participants
        ],
        "transcript": transcript_rows,
    }
    return json.dumps(payload, indent=2)


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    fence = _JSON_BLOCK_RE.search(text)
    if fence is not None:
        text = fence.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            text = text[start : end + 1]
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("moderator response must be a JSON object")
    return parsed


def _parse_decision(raw_text: str) -> ModeratorDecision:
    obj = _extract_json_object(raw_text)
    action = str(obj.get("action", "")).strip()
    if action not in MODERATOR_ACTIONS:
        raise ValueError(f"invalid moderator action: {action!r}")
    raw_ranking = obj.get("speaker_ranking")
    if not isinstance(raw_ranking, list) or not all(
        isinstance(item, str) for item in raw_ranking
    ):
        raise ValueError("speaker_ranking must be a list of participant IDs")
    private_nudge = str(obj.get("private_nudge") or "").strip()
    raw_visible = obj.get("visible_steering")
    visible_steering = (
        str(raw_visible).strip()
        if isinstance(raw_visible, str) and raw_visible.strip()
        else None
    )
    reasoning = str(obj.get("reasoning") or "").strip()
    return ModeratorDecision(
        action=action,
        speaker_ranking=tuple(item.strip() for item in raw_ranking if item.strip()),
        private_nudge=private_nudge,
        visible_steering=visible_steering,
        reasoning=reasoning,
    )


def _extract_completion_text(payload: dict[str, Any]) -> str:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("completion response missing choices")
    first = choices[0]
    if not isinstance(first, dict):
        raise ValueError("completion choice must be an object")
    message = first.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
        raise ValueError("completion message missing text content")
    return str(message["content"])


def _completions_endpoint(base_url: str) -> str:
    base = base_url.rstrip("/")
    suffix = "/chat/completions" if base.endswith("/v1") else "/v1/chat/completions"
    return base + suffix


class OpenAICompatModerator:
    """Moderator backend calling any OpenAI-compatible `/v1/chat/completions` URL."""

    def __init__(  # noqa: PLR0913 -- keyword-only settings of one HTTP client
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout_seconds: float = 60.0,
        backend_name: str = "openai_compat",
        full_route_base_url: str | None = None,
    ) -> None:
        self._endpoint = _completions_endpoint(base_url)
        # Set only for a Hermes gateway that Campo manages. A URL's shape does not
        # prove that, and a retry would resend the snapshot and key outside the
        # configured path.
        self._full_route = (
            _completions_endpoint(full_route_base_url) if full_route_base_url else None
        )
        self._api_key = api_key
        self._model = model
        self._timeout_seconds = timeout_seconds
        self._backend_name = backend_name

    def _call_api(self, prompt: str) -> dict[str, Any]:
        try:
            return self._post(self._endpoint, prompt)
        except urllib.error.HTTPError as exc:
            if exc.code != 404 or self._full_route is None:
                raise
        # A gateway not restarted since the plugin was rendered, or a Hermes image
        # without plugin routes, has no lean route. Keep moderating at full cost.
        logger.warning(
            "moderator gateway has no tool-free route; using the full agent route. "
            "Restart the moderator's Hermes gateway to load the campo-moderator plugin."
        )
        return self._post(self._full_route, prompt)

    def _post(self, endpoint: str, prompt: str) -> dict[str, Any]:
        body = json.dumps(
            {
                "model": self._model,
                "temperature": DEFAULT_MODERATOR_TEMPERATURE,
                "max_tokens": DEFAULT_MODERATOR_MAX_TOKENS,
                "messages": [
                    {"role": "system", "content": MODERATOR_SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
            }
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        req = urllib.request.Request(  # noqa: S310 -- configured moderator URL
            endpoint, data=body, headers=headers, method="POST"
        )
        with urllib.request.urlopen(req, timeout=self._timeout_seconds) as resp:  # noqa: S310 -- configured moderator URL
            raw = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("moderator endpoint returned non-object JSON")
        return parsed

    def decide(self, request: ModeratorRequest) -> ModeratorOutcome:
        started = time.monotonic()
        raw_text = ""
        usage: dict[str, Any] = {}
        try:
            payload = self._call_api(prompt=_format_prompt(request))
            if isinstance(payload.get("usage"), dict):
                usage = dict(payload["usage"])
            raw_text = _extract_completion_text(payload)
            decision = _parse_decision(raw_text)
            return ModeratorOutcome(
                decision=decision,
                backend_name=self._backend_name,
                model_name=self._model,
                latency_ms=int((time.monotonic() - started) * 1000),
                usage=usage,
                raw_response=raw_text,
            )
        # `HTTPException` covers a reply that is cut off (`IncompleteRead`), which is
        # not an `OSError`.
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            OSError,
            TimeoutError,
            ValueError,
        ) as exc:
            return ModeratorOutcome(
                decision=fallback_decision(request, str(exc)),
                backend_name=self._backend_name,
                model_name=self._model,
                latency_ms=int((time.monotonic() - started) * 1000),
                usage=usage,
                raw_response=raw_text,
                fallback_used=True,
                error=str(exc),
            )
