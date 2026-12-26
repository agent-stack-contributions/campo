"""Crash-safe JSON state and append-only turn logs for roundtable discussions.

Stores per-discussion snapshots (`state.json`) and decision traces
(`turns.jsonl`) under `<state_dir>/discussions/` with `0600` permissions so
interrupted sessions stay inspectable and moderator logs can be replayed
offline against alternative backends such as Jev.
"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from control_plane.common.yaml_io import atomic_write_json


def _merge_watcher_state(
    current: dict[str, Any],
    *,
    stream_cursors: Mapping[str, int] | None,
    topics: Mapping[str, str] | None,
    trigger_ids: Sequence[int] | None,
    max_trigger_history: int,
) -> tuple[dict[str, Any], bool]:
    """Return merged watcher state and whether any persisted field changed."""
    orig_cursors = {
        str(k): int(v) for k, v in dict(current.get("stream_cursors") or {}).items()
    }
    orig_topics = {str(k): str(v) for k, v in dict(current.get("topics") or {}).items()}
    orig_ids = [int(item) for item in current.get("trigger_ids", [])]
    merged_cursors = dict(orig_cursors)
    for key, value in (stream_cursors or {}).items():
        skey, ival = str(key), int(value)
        merged_cursors[skey] = (
            max(merged_cursors[skey], ival) if skey in merged_cursors else ival
        )
    merged_topics = {
        **orig_topics,
        **{str(k): str(v) for k, v in (topics or {}).items()},
    }
    merged_ids = (
        sorted(set(orig_ids) | {int(item) for item in trigger_ids})[
            -max_trigger_history:
        ]
        if trigger_ids
        else list(orig_ids)
    )
    updated: dict[str, Any] = {
        **current,
        "stream_cursors": merged_cursors,
        "topics": merged_topics,
        "trigger_ids": merged_ids,
    }
    changed = (
        merged_cursors != orig_cursors
        or merged_topics != orig_topics
        or merged_ids != orig_ids
    )
    return updated, changed


def topic_key(stream: str, topic: str) -> str:
    """Return a stable lookup key for a Zulip stream and topic pair."""
    return f"{stream.strip()}::{topic.strip()}"


class DiscussionStore:
    """Persist watcher cursors, discussion snapshots, and replayable turn logs."""

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = root_dir
        self.root_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root_dir, 0o700)

    def _watcher_path(self) -> Path:
        return self.root_dir / "watcher_state.json"

    def _watcher_lock_path(self) -> Path:
        return self.root_dir / "watcher_state.lock"

    def _discussion_dir(self, discussion_id: str) -> Path:
        if not discussion_id or any(ch in discussion_id for ch in ("/", "\\", "..")):
            raise ValueError(f"invalid discussion id: {discussion_id!r}")
        path = self.root_dir / discussion_id
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)
        return path

    def load_watcher_state(self) -> dict[str, Any]:
        """Return per-stream watcher cursors and active topic mappings."""
        path = self._watcher_path()
        if not path.is_file():
            return {"stream_cursors": {}, "topics": {}, "trigger_ids": []}
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"stream_cursors": {}, "topics": {}, "trigger_ids": []}
        data.setdefault("stream_cursors", {})
        data.setdefault("topics", {})
        data.setdefault("trigger_ids", [])
        return data

    def save_watcher_state(self, state: dict[str, Any]) -> None:
        """Atomically persist watcher cursor state with `0600` permissions."""
        atomic_write_json(self._watcher_path(), state, mode=0o600)

    def update_watcher_state(
        self,
        *,
        stream_cursors: Mapping[str, int] | None = None,
        topics: Mapping[str, str] | None = None,
        trigger_ids: Sequence[int] | None = None,
        max_trigger_history: int = 500,
    ) -> dict[str, Any]:
        """Merge watcher updates under an exclusive file lock; skip no-op writes."""
        lock_fd = os.open(self._watcher_lock_path(), os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(lock_fd, "a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                current = self.load_watcher_state()
                updated, changed = _merge_watcher_state(
                    current,
                    stream_cursors=stream_cursors,
                    topics=topics,
                    trigger_ids=trigger_ids,
                    max_trigger_history=max_trigger_history,
                )
                if changed or not self._watcher_path().is_file():
                    self.save_watcher_state(updated)
                return updated
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def load_state(self, discussion_id: str) -> dict[str, Any]:
        """Load one discussion's state snapshot."""
        path = self._discussion_dir(discussion_id) / "state.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"discussion state is not a mapping: {path}")
        return data

    def save_state(self, discussion_id: str, state: dict[str, Any]) -> None:
        """Atomically save one discussion's state snapshot (`0600`)."""
        path = self._discussion_dir(discussion_id) / "state.json"
        atomic_write_json(path, state, mode=0o600)

    def append_turn_log(self, discussion_id: str, entry: dict[str, Any]) -> None:
        """Append one structured event (turn or moderator decision) to `turns.jsonl`."""
        path = self._discussion_dir(discussion_id) / "turns.jsonl"
        line = json.dumps(entry, sort_keys=True) + "\n"
        fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()

    def read_turn_logs(self, discussion_id: str) -> list[dict[str, Any]]:
        """Read all structured JSONL events recorded for one discussion."""
        path = self._discussion_dir(discussion_id) / "turns.jsonl"
        if not path.is_file():
            return []
        entries: list[dict[str, Any]] = []
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            item = json.loads(line)
            if isinstance(item, dict):
                entries.append(item)
        return entries

    def list_discussions(self) -> list[dict[str, Any]]:
        """Return every persisted discussion snapshot ordered by creation time."""
        items: list[dict[str, Any]] = []
        for child in sorted(self.root_dir.iterdir()):
            state_file = child / "state.json"
            if child.is_dir() and state_file.is_file():
                try:
                    data = json.loads(state_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(data, dict):
                    items.append(data)
        items.sort(key=lambda row: str(row.get("created_at", "")))
        return items
