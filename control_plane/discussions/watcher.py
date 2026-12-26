"""Stream watcher and human-override dispatch for moderated Zulip roundtables."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from control_plane.discussions.protocol import (
    detect_human_override,
    parse_roundtable_trigger,
)
from control_plane.discussions.store import topic_key

if TYPE_CHECKING:
    from control_plane.discussions.runner import RoundtableRunner

# Cap watcher history scans to recent messages so polling stays cheap and fast.
DEFAULT_WATCH_SCAN_LIMIT = 50
# Retain the most recent trigger message IDs to keep watcher_state.json bounded.
MAX_TRIGGER_HISTORY = 500


def seed_stream_cursors(runner: RoundtableRunner, streams: Sequence[str]) -> int:
    """Return the highest current message ID across `streams` without replaying."""
    highest = 0
    for stream in streams:
        msgs = runner.zulip.get_messages(
            runner.options.moderator_poster_auth,
            narrow=[{"operator": "channel", "operand": stream}],
            anchor="newest",
            num_before=1,
            num_after=0,
        )
        for msg in msgs:
            highest = max(highest, int(msg.get("id") or 0))
    return highest


def _process_watch_message(
    runner: RoundtableRunner,
    stream: str,
    msg: dict[str, Any],
    watcher: dict[str, Any],
    seen_triggers: set[int],
) -> dict[str, Any] | None:
    msg_id = int(msg.get("id") or 0)
    topic = str(msg.get("subject") or msg.get("topic") or "").strip()
    content = str(msg.get("content") or "")
    existing_id = watcher.get("topics", {}).get(topic_key(stream, topic))
    if existing_id and runner.is_human_message(msg):
        override = detect_human_override(content)
        if override in ("resume", "wrap_up", "stop"):
            state = runner.store.load_state(existing_id)
            if state.get("phase") != "paused":
                return None
            return runner.resume_paused(
                existing_id,
                wrap_up=(override == "wrap_up"),
                stop=(override == "stop"),
            )
    if msg_id in seen_triggers:
        return None
    try:
        spec = parse_roundtable_trigger(
            content, policy=runner.options.policy, available=runner.available_info
        )
    except ValueError:
        return None
    if spec is None:
        return None
    seen_triggers.add(msg_id)
    return runner.run_roundtable(
        stream=stream,
        topic=topic,
        opening_prompt=content,
        spec=spec,
        trigger_message_id=msg_id,
    )


def poll_streams_once(
    runner: RoundtableRunner, streams: Sequence[str]
) -> list[dict[str, Any]]:
    """Poll configured Zulip streams once for new triggers or paused overrides."""
    watcher = runner.store.load_watcher_state()
    last_id = watcher.get("last_message_id")
    if last_id is None:
        watcher["last_message_id"] = seed_stream_cursors(runner, streams)
        runner.store.save_watcher_state(watcher)
        return []
    updates: list[dict[str, Any]] = []
    max_seen = int(last_id)
    seen_triggers = {int(item) for item in watcher.get("trigger_ids", [])}
    for stream in streams:
        msgs = runner.zulip.get_messages(
            runner.options.moderator_poster_auth,
            narrow=[{"operator": "channel", "operand": stream}],
            anchor=int(last_id),
            num_before=0,
            num_after=DEFAULT_WATCH_SCAN_LIMIT,
        )
        for msg in sorted(msgs, key=lambda row: int(row.get("id") or 0)):
            msg_id = int(msg.get("id") or 0)
            if msg_id <= int(last_id):
                continue
            max_seen = max(max_seen, msg_id)
            result = _process_watch_message(runner, stream, msg, watcher, seen_triggers)
            if result is not None:
                # Reload watcher state after run_roundtable writes `topics` so the
                # final cursor save never wipes newly registered topic mappings.
                watcher = runner.store.load_watcher_state()
                updates.append(result)
    watcher["last_message_id"] = max_seen
    watcher["trigger_ids"] = sorted(seen_triggers)[-MAX_TRIGGER_HISTORY:]
    runner.store.save_watcher_state(watcher)
    return updates
