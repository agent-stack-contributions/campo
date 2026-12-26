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


def seed_stream_cursor(runner: RoundtableRunner, stream: str) -> int:
    """Return the highest current message ID in `stream` without replaying history."""
    msgs = runner.zulip.get_messages(
        runner.options.moderator_poster_auth,
        narrow=[{"operator": "stream", "operand": stream}],
        anchor="newest",
        num_before=1,
        num_after=0,
    )
    highest = 0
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
    is_human = runner.is_human_message(msg)
    is_lead_bot = runner.is_lead_bot_message(msg)
    existing_id = watcher.get("topics", {}).get(topic_key(stream, topic))
    if existing_id and is_human:
        override = detect_human_override(content)
        if override in ("resume", "wrap_up", "stop"):
            state = runner.store.load_state(existing_id)
            if state.get("phase") != "paused":
                return None
            # Ignore stale overrides at or behind the discussion cursor so an
            # older `resume` message cannot unpause a later `pause`.
            if msg_id <= int(state.get("last_message_id") or 0):
                return None
            return runner.resume_paused(
                existing_id,
                wrap_up=(override == "wrap_up"),
                stop=(override == "stop"),
                override_message_id=msg_id,
            )
    # Fail closed on trigger authorization before parsing so unauthorized humans,
    # non-lead bots, and bots echoing triggers in existing topics never start runs.
    if existing_id and not is_human:
        return None
    if not (is_human or is_lead_bot):
        return None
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
    """Poll each configured Zulip stream with its own independent cursor."""
    watcher = runner.store.load_watcher_state()
    cursors: dict[str, int] = {
        str(k): int(v) for k, v in dict(watcher.get("stream_cursors") or {}).items()
    }
    updates: list[dict[str, Any]] = []
    seen_triggers = {int(item) for item in watcher.get("trigger_ids", [])}
    for stream in streams:
        if stream not in cursors:
            seeded = seed_stream_cursor(runner, stream)
            watcher = runner.store.update_watcher_state(
                stream_cursors={stream: seeded},
                max_trigger_history=MAX_TRIGGER_HISTORY,
            )
            cursors[stream] = int(
                dict(watcher.get("stream_cursors") or {}).get(stream, seeded)
            )
            continue
        last_id = cursors[stream]
        stream_max = last_id
        msgs = runner.zulip.get_messages(
            runner.options.moderator_poster_auth,
            narrow=[{"operator": "stream", "operand": stream}],
            anchor=last_id,
            num_before=0,
            num_after=DEFAULT_WATCH_SCAN_LIMIT,
        )
        new_msgs = [
            msg
            for msg in sorted(msgs, key=lambda row: int(row.get("id") or 0))
            if int(msg.get("id") or 0) > last_id
        ]
        if new_msgs:
            # Reload before dispatch so overrides see topics registered
            # concurrently by `campo discuss start`.
            watcher = runner.store.load_watcher_state()
            seen_triggers = {int(item) for item in watcher.get("trigger_ids", [])}
        new_triggers: list[int] = []
        for msg in new_msgs:
            msg_id = int(msg.get("id") or 0)
            stream_max = max(stream_max, msg_id)
            before_count = len(seen_triggers)
            result = _process_watch_message(runner, stream, msg, watcher, seen_triggers)
            if len(seen_triggers) > before_count:
                new_triggers.append(msg_id)
            if result is not None:
                # Reload watcher state after run_roundtable writes `topics`.
                watcher = runner.store.load_watcher_state()
                updates.append(result)
        if stream_max > last_id or new_triggers:
            watcher = runner.store.update_watcher_state(
                stream_cursors={stream: stream_max},
                trigger_ids=new_triggers or None,
                max_trigger_history=MAX_TRIGGER_HISTORY,
            )
            cursors[stream] = int(
                dict(watcher.get("stream_cursors") or {}).get(stream, stream_max)
            )
    return updates
