"""Three-phase moderated roundtable runner and Zulip stream watcher."""

from __future__ import annotations

import concurrent.futures
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from control_plane.discussions.clients import (
    HermesEndpoint,
    HermesRunClient,
    PaperclipCrossPoster,
    ParticipantTurnResult,
    ZulipBotAuth,
    ZulipDiscussionClient,
)
from control_plane.discussions.moderator import ModeratorBackend, ModeratorRequest
from control_plane.discussions.prompts import (
    OVERRIDE_MESSAGES,
    _fallback_synthesis,
    build_decision_log,
    build_initial_state,
    build_turn_log,
    deserialize_spec,
    deserialize_transcript,
    replay_discussion,
    round_one_prompt,
    round_two_prompt,
    serialize_transcript,
    synthesis_prompt,
)
from control_plane.discussions.protocol import (
    MODERATOR_LABEL,
    ParticipantInfo,
    RoundtablePolicy,
    RoundtableSpec,
    TranscriptEntry,
    detect_human_override,
    enforce_bounds,
    sanitize_bot_mentions,
)
from control_plane.discussions.store import DiscussionStore, topic_key
from control_plane.discussions.watcher import (
    DEFAULT_WATCH_SCAN_LIMIT,
    MAX_TRIGGER_HISTORY,
    poll_streams_once,
)

__all__ = [
    "ParticipantRuntime",
    "RoundtableRunner",
    "RunnerOptions",
    "RunnerServices",
    "replay_discussion",
]


@dataclass(frozen=True)
class ParticipantRuntime:
    """Runtime bindings for one Zulip-enabled Hermes participant."""

    info: ParticipantInfo
    hermes: HermesEndpoint
    zulip_auth: ZulipBotAuth


@dataclass(frozen=True)
class RunnerServices:
    """External clients and storage injected into `RoundtableRunner`."""

    zulip: ZulipDiscussionClient
    hermes: HermesRunClient
    moderator: ModeratorBackend
    store: DiscussionStore


@dataclass(frozen=True)
class RunnerOptions:
    """Policy and identity configuration for `RoundtableRunner`."""

    policy: RoundtablePolicy
    moderator_poster_auth: ZulipBotAuth
    human_emails: frozenset[str] = frozenset()
    paperclip_poster: PaperclipCrossPoster | None = None


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _advance_cursor(state: dict[str, Any], message_id: int | None) -> None:
    if message_id is not None:
        state["last_message_id"] = max(
            int(state.get("last_message_id") or 0), message_id
        )


def _state_ids(state: dict[str, Any]) -> tuple[str, str, str]:
    return str(state["discussion_id"]), str(state["stream"]), str(state["topic"])


class RoundtableRunner:
    """Execute, watch, pause, resume, and close moderated Zulip roundtables."""

    def __init__(
        self,
        services: RunnerServices,
        participants: Sequence[ParticipantRuntime],
        options: RunnerOptions,
    ) -> None:
        self._services = services
        self._participants = {item.info.id: item for item in participants}
        self._participant_order = tuple(item.info.id for item in participants)
        self.options = options
        self._bot_emails = frozenset(
            item.info.zulip_email.lower() for item in participants
        ) | {options.moderator_poster_auth.email.lower()}
        self._lead_bot_emails = frozenset(
            item.info.zulip_email.lower()
            for item in participants
            if item.info.role == "lead"
        )
        self._bot_names = tuple(item.info.name for item in participants)

    @property
    def zulip(self) -> ZulipDiscussionClient:
        return self._services.zulip

    @property
    def store(self) -> DiscussionStore:
        return self._services.store

    @property
    def available_info(self) -> list[ParticipantInfo]:
        return [self._participants[pid].info for pid in self._participant_order]

    def _post_moderator(self, stream: str, topic: str, text: str) -> int:
        cleaned = sanitize_bot_mentions(text.strip(), self._bot_names)
        return self.zulip.send_topic_message(
            self.options.moderator_poster_auth,
            stream=stream,
            topic=topic,
            content=f"{MODERATOR_LABEL} {cleaned}",
        )

    def _post_participant(
        self, runtime: ParticipantRuntime, stream: str, topic: str, text: str
    ) -> int:
        cleaned = sanitize_bot_mentions(text.strip(), self._bot_names)
        return self.zulip.send_topic_message(
            runtime.zulip_auth, stream=stream, topic=topic, content=cleaned
        )

    def is_human_message(self, message: dict[str, Any]) -> bool:
        """Return True only when a message comes from an explicitly allowed human."""
        sender = str(message.get("sender_email") or "").strip().lower()
        if not sender or sender in self._bot_emails or message.get("is_me_message"):
            return False
        # Fail closed when human_emails is empty so arbitrary non-bot accounts
        # cannot issue pause/stop/wrap-up overrides or inject transcript lines.
        return sender in self.options.human_emails

    def is_lead_bot_message(self, message: dict[str, Any]) -> bool:
        """Return True when a message comes from a configured `lead`-role bot."""
        sender = str(message.get("sender_email") or "").strip().lower()
        return bool(sender) and sender in self._lead_bot_emails

    def _log_turn(
        self, did: str, phase: str, speaker_id: str, res: ParticipantTurnResult
    ) -> None:
        self.store.append_turn_log(
            did, build_turn_log(phase, speaker_id, res, _utc_now())
        )

    def _ingest_human_updates(self, state: dict[str, Any]) -> str | None:
        stream, topic = str(state["stream"]), str(state["topic"])
        last_seen = int(state.get("last_message_id") or 0)
        messages = self.zulip.get_messages(
            self.options.moderator_poster_auth,
            # Use `stream` narrow operator consistently with `send_topic_message`
            # (`type: "stream"`) for compatibility across all Zulip versions.
            narrow=[
                {"operator": "stream", "operand": stream},
                {"operator": "topic", "operand": topic},
            ],
            anchor=last_seen if last_seen > 0 else "newest",
            num_before=0 if last_seen > 0 else DEFAULT_WATCH_SCAN_LIMIT,
            num_after=DEFAULT_WATCH_SCAN_LIMIT if last_seen > 0 else 0,
        )
        transcript = deserialize_transcript(state["transcript"])
        override: str | None = None
        for msg in sorted(messages, key=lambda row: int(row.get("id") or 0)):
            msg_id = int(msg.get("id") or 0)
            if msg_id <= last_seen:
                continue
            last_seen = msg_id
            if not self.is_human_message(msg):
                continue
            content = str(msg.get("content") or "").strip()
            if not content:
                continue
            if (detected := detect_human_override(content)) is not None:
                override = detected
                continue
            transcript.append(
                TranscriptEntry(
                    len(transcript) + 1,
                    "human",
                    str(msg.get("sender_email") or "human"),
                    str(msg.get("sender_full_name") or "Operator"),
                    True,
                    content,
                    msg_id,
                )
            )
        state["last_message_id"] = last_seen
        state["transcript"] = serialize_transcript(transcript)
        return override

    def _run_blind_round_one(self, state: dict[str, Any], spec: RoundtableSpec) -> None:
        did, stream, topic = _state_ids(state)
        names = ", ".join(self._participants[p].info.name for p in spec.participants)
        # When started directly (`trigger_message_id` is None), anchor the cursor
        # at the opener message so historical topic messages (including old `stop`
        # commands) never hijack the new run. After anchoring, bot replies do not
        # advance `last_message_id` so mid-turn human overrides are never skipped.
        opener_id = self._post_moderator(
            stream,
            topic,
            f"Starting moderated `{spec.mode}` roundtable ({names}, "
            f"min rounds: {spec.min_rounds}, max turns: {spec.max_turns}). "
            "Human controls: `pause`, `stop`, or `wrap up`.",
        )
        if int(state.get("last_message_id") or 0) == 0:
            state["last_message_id"] = opener_id
        prompt = round_one_prompt(
            stream, topic, str(state["opening_prompt"]), spec.mode
        )

        def _invoke(pid: str) -> tuple[str, ParticipantTurnResult]:
            rt = self._participants[pid]
            res = self._services.hermes.run_turn(
                rt.hermes,
                prompt=prompt,
                instructions="Write an independent Phase 1 opening position.",
                session_id=f"roundtable-{did}-r1-{pid}",
                timeout_seconds=spec.round_one_timeout_seconds,
            )
            return pid, res

        results: dict[str, ParticipantTurnResult] = {}
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=len(spec.participants)
        ) as pool:
            for fut in concurrent.futures.as_completed(
                [pool.submit(_invoke, pid) for pid in spec.participants]
            ):
                pid, res = fut.result()
                results[pid] = res

        transcript = deserialize_transcript(state["transcript"])
        turns = int(state.get("completed_turns") or 0)
        for pid in spec.participants:
            rt, res = self._participants[pid], results[pid]
            self._log_turn(did, "round_one", pid, res)
            if not res.text:
                continue
            msg_id = self._post_participant(rt, stream, topic, res.text)
            turns += 1
            transcript.append(
                TranscriptEntry(
                    turns, "round_one", pid, rt.info.name, False, res.text, msg_id
                )
            )
            state["last_speaker"] = pid
        state.update(
            transcript=serialize_transcript(transcript),
            completed_turns=turns,
            completed_rounds=1,
            phase="debating",
        )
        self.store.save_state(did, state)

    def _handle_override(self, state: dict[str, Any], override: str) -> str:
        did, stream, topic = _state_ids(state)
        text, phase = OVERRIDE_MESSAGES[override]
        self._post_moderator(stream, topic, text)
        state["phase"] = phase
        self.store.save_state(did, state)
        return phase

    def _run_debate_loop(self, state: dict[str, Any], spec: RoundtableSpec) -> str:
        did, stream, topic = _state_ids(state)
        participants = [self._participants[pid].info for pid in spec.participants]
        while state.get("phase") == "debating":
            override = self._ingest_human_updates(state)
            if override in ("stop", "pause", "wrap_up"):
                return self._handle_override(state, override)
            transcript = deserialize_transcript(state["transcript"])
            rounds = int(state.get("completed_rounds") or 1)
            turns = int(state.get("completed_turns") or 0)
            req = ModeratorRequest(
                stream=stream,
                topic=topic,
                opening_prompt=str(state["opening_prompt"]),
                spec=spec,
                participants=participants,
                transcript=transcript,
                completed_rounds=rounds,
                completed_turns=turns,
                last_speaker=(
                    str(state["last_speaker"]) if state.get("last_speaker") else None
                ),
            )
            outcome = self._services.moderator.decide(req)
            enforced = enforce_bounds(
                outcome.decision,
                completed_rounds=rounds,
                completed_turns=turns,
                spec=spec,
                last_speaker=req.last_speaker,
            )
            self.store.append_turn_log(
                did, build_decision_log(req, outcome, enforced, _utc_now())
            )
            if enforced.visible_steering:
                self._post_moderator(stream, topic, enforced.visible_steering)
            if enforced.action == "close_and_synthesize":
                break
            next_id = enforced.speaker_ranking[0]
            rt = self._participants[next_id]
            res = self._services.hermes.run_turn(
                rt.hermes,
                prompt=round_two_prompt(
                    stream,
                    topic,
                    str(state["opening_prompt"]),
                    transcript,
                    enforced.private_nudge,
                ),
                instructions="Follow your role brief and the private moderator note.",
                session_id=f"roundtable-{did}-t{turns + 1}-{next_id}",
                timeout_seconds=self.options.policy.turn_timeout_seconds,
            )
            self._log_turn(did, "debate", next_id, res)
            turns += 1
            if res.text:
                msg_id = self._post_participant(rt, stream, topic, res.text)
                transcript.append(
                    TranscriptEntry(
                        turns, "debate", next_id, rt.info.name, False, res.text, msg_id
                    )
                )
            state.update(
                transcript=serialize_transcript(transcript),
                completed_turns=turns,
                completed_rounds=max(1, turns // max(1, len(spec.participants))),
                last_speaker=next_id,
            )
            self.store.save_state(did, state)
        state["phase"] = "synthesizing"
        self.store.save_state(did, state)
        return "synthesizing"

    def _run_synthesis(self, state: dict[str, Any], spec: RoundtableSpec) -> None:
        did, stream, topic = _state_ids(state)
        rt = self._participants[spec.synthesizer]
        transcript = deserialize_transcript(state["transcript"])
        res = self._services.hermes.run_turn(
            rt.hermes,
            prompt=synthesis_prompt(
                stream, topic, str(state["opening_prompt"]), transcript
            ),
            instructions="Write the concise four-section closing synthesis.",
            session_id=f"roundtable-{did}-synthesis",
            timeout_seconds=self.options.policy.turn_timeout_seconds,
        )
        text = res.text or _fallback_synthesis()
        msg_id = self._post_participant(rt, stream, topic, text)
        turns = int(state.get("completed_turns") or 0) + 1
        transcript.append(
            TranscriptEntry(
                turns, "synthesis", rt.info.id, rt.info.name, False, text, msg_id
            )
        )
        self._log_turn(did, "synthesis", rt.info.id, res)
        issue_note = ""
        if spec.issue_ref and self.options.paperclip_poster is None:
            issue_note = (
                f" (Could not cross-post to {spec.issue_ref}: Paperclip owner "
                "credentials are not configured; set "
                "zulip.discussions.paperclip_env_file or delivery.env_file.)"
            )
        elif spec.issue_ref and self.options.paperclip_poster is not None:
            comment = (
                f"Roundtable synthesis from Zulip `#{stream} > {topic}`:\n\n{text}"
            )
            try:
                issue_url = self.options.paperclip_poster.post_synthesis(
                    spec.issue_ref, comment
                )
                state["paperclip_issue_url"] = issue_url
                issue_note = f" Cross-posted to {spec.issue_ref} ({issue_url})."
            except Exception as exc:
                state["paperclip_error"] = str(exc)
                issue_note = f" (Could not cross-post to {spec.issue_ref}: {exc})"
        close_id = self._post_moderator(
            stream, topic, f"Roundtable closed. Synthesis recorded above.{issue_note}"
        )
        del close_id
        state.update(
            transcript=serialize_transcript(transcript),
            completed_turns=turns,
            synthesis=text,
            phase="closed",
            closed_at=_utc_now(),
        )
        self.store.save_state(did, state)

    def run_roundtable(
        self,
        *,
        stream: str,
        topic: str,
        opening_prompt: str,
        spec: RoundtableSpec,
        trigger_message_id: int | None = None,
    ) -> dict[str, Any]:
        """Execute a new roundtable from blind Round 1 through clean synthesis."""
        did = uuid.uuid4().hex[:12]
        state = build_initial_state(
            spec,
            {
                "discussion_id": did,
                "stream": stream,
                "topic": topic,
                "opening_prompt": opening_prompt,
                "trigger_message_id": trigger_message_id,
                "created_at": _utc_now(),
            },
        )
        self.store.save_state(did, state)
        watcher = self.store.load_watcher_state()
        watcher.setdefault("topics", {})[topic_key(stream, topic)] = did
        if trigger_message_id is not None:
            ids = list(watcher.get("trigger_ids", []))
            if trigger_message_id not in ids:
                ids.append(trigger_message_id)
            watcher["trigger_ids"] = ids[-MAX_TRIGGER_HISTORY:]
        self.store.save_watcher_state(watcher)
        self._run_blind_round_one(state, spec)
        if self._run_debate_loop(state, spec) == "synthesizing":
            self._run_synthesis(state, spec)
        return state

    def resume_paused(
        self,
        discussion_id: str,
        *,
        wrap_up: bool = False,
        stop: bool = False,
        override_message_id: int | None = None,
    ) -> dict[str, Any]:
        """Resume, wrap up, or stop a paused roundtable."""
        state = self.store.load_state(discussion_id)
        if state.get("phase") != "paused":
            return state
        if stop:
            _advance_cursor(state, override_message_id)
            self._handle_override(state, "stop")
            return state
        spec = deserialize_spec(state["spec"])
        if wrap_up:
            # Ingest operator comments posted while paused BEFORE advancing
            # last_message_id past wrap up; honor a trailing stop instead.
            override = self._ingest_human_updates(state)
            _advance_cursor(state, override_message_id)
            if override == "stop":
                self._handle_override(state, "stop")
                return state
            state["phase"] = "synthesizing"
            self.store.save_state(discussion_id, state)
            self._run_synthesis(state, spec)
            return state
        _advance_cursor(state, override_message_id)
        state["phase"] = "debating"
        self.store.save_state(discussion_id, state)
        if self._run_debate_loop(state, spec) == "synthesizing":
            self._run_synthesis(state, spec)
        return state

    def poll_once(self, streams: Sequence[str]) -> list[dict[str, Any]]:
        """Poll configured Zulip streams once for new triggers or paused overrides."""
        return poll_streams_once(self, streams)
