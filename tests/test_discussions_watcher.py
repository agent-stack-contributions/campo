"""Tests for watcher authorization, per-stream cursors, and direct start anchoring."""

from __future__ import annotations

from pathlib import Path

from control_plane.discussions.protocol import RoundtablePolicy, build_roundtable_spec
from tests.test_discussions_runner import _FakeServices, _make_runner


def test_trigger_authorization_and_fail_closed_human_emails(tmp_path: Path) -> None:
    fake = _FakeServices(
        [
            {
                "action": "close_and_synthesize",
                "speaker_ranking": ["chief", "arch"],
                "private_nudge": "Close.",
                "visible_steering": "Done.",
                "reasoning": "wrap",
            }
        ]
    )
    server, port = fake.start_server()
    try:
        # Empty human_emails fails closed: non-bot users cannot trigger or override.
        closed_runner, closed_store = _make_runner(
            tmp_path / "closed", port, human_emails=frozenset()
        )
        assert closed_runner.poll_once(["strategy"]) == []
        fake.add_message(
            "stranger@example.com",
            "Stranger",
            "strategy",
            "T1",
            "[roundtable mode=explore min_rounds=1 max_turns=4] unauthorized",
        )
        fake.add_message(
            "arch@chat.example",
            "Gideon",
            "strategy",
            "T2",
            "[roundtable mode=explore min_rounds=1 max_turns=4] non-lead bot",
        )
        assert closed_runner.poll_once(["strategy"]) == []
        assert closed_store.list_discussions() == []

        # Lead bot CAN start a fresh topic, but quoting a trigger later does not re-trigger.
        lead_runner, lead_store = _make_runner(tmp_path / "lead", port)
        assert lead_runner.poll_once(["strategy"]) == []
        fake.add_message(
            "chief@chat.example",
            "Miriam",
            "strategy",
            "Lead Topic",
            "[roundtable mode=explore min_rounds=1 max_turns=4] lead debate",
        )
        started = lead_runner.poll_once(["strategy"])
        assert len(started) == 1
        assert started[0]["phase"] == "closed"
        fake.add_message(
            "chief@chat.example",
            "Miriam",
            "strategy",
            "Lead Topic",
            "Quoting [roundtable mode=explore] must not restart",
        )
        assert lead_runner.poll_once(["strategy"]) == []
        assert len(lead_store.list_discussions()) == 1
    finally:
        server.shutdown()


def test_multistream_cursors_isolated(tmp_path: Path) -> None:
    fake = _FakeServices(
        [
            {
                "action": "next_speaker",
                "speaker_ranking": ["chief", "arch"],
                "private_nudge": "Keep pushing.",
                "visible_steering": None,
                "reasoning": "continue",
            }
        ]
    )
    server, port = fake.start_server()
    try:
        runner, store = _make_runner(tmp_path, port)
        assert runner.poll_once(["alpha", "beta"]) == []
        # Trigger on beta runs synchronously; while beta runs, a message arrives on alpha.
        fake.queued_human_messages.append(
            (
                "alpha",
                "Alpha Topic",
                "[roundtable mode=explore min_rounds=1 max_turns=3] alpha trigger",
            )
        )
        fake.add_message(
            "stefan@example.com",
            "Stefan",
            "beta",
            "Beta Topic",
            "[roundtable mode=explore min_rounds=1 max_turns=4] beta trigger",
        )
        first = runner.poll_once(["alpha", "beta"])
        assert [row["stream"] for row in first] == ["beta"]
        second = runner.poll_once(["alpha", "beta"])
        assert [row["stream"] for row in second] == ["alpha"]
        assert len(store.list_discussions()) == 2
    finally:
        server.shutdown()


def test_direct_start_ignores_old_stop_and_warns_without_paperclip_env(
    tmp_path: Path,
) -> None:
    fake = _FakeServices(
        [
            {
                "action": "close_and_synthesize",
                "speaker_ranking": ["chief", "arch"],
                "private_nudge": "Synthesize.",
                "visible_steering": "Closing.",
                "reasoning": "done",
            }
        ]
    )
    fake.add_message("stefan@example.com", "Stefan", "strategy", "Old Stop", "stop")
    server, port = fake.start_server()
    try:
        runner, _ = _make_runner(tmp_path, port, enable_paperclip=False)
        spec = build_roundtable_spec(
            mode="explore",
            policy=RoundtablePolicy(
                default_mode="handoff",
                default_min_rounds=1,
                default_max_turns=3,
                hard_max_turns=6,
                round_one_timeout_seconds=10,
                turn_timeout_seconds=10,
            ),
            available=runner.available_info,
            params={"min_rounds": "1", "max_turns": "3", "issue": "SIM-9"},
        )
        result = runner.run_roundtable(
            stream="strategy",
            topic="Old Stop",
            opening_prompt="Fresh run on old topic",
            spec=spec,
        )
        assert result["phase"] == "closed"
        contents = [m["content"] for m in fake.zulip_messages]
        assert any(
            "Paperclip owner credentials are not configured" in c for c in contents
        )
    finally:
        server.shutdown()


def test_stale_resume_before_pause_ignored_and_stop_advances_cursor(
    tmp_path: Path,
) -> None:
    fake = _FakeServices(
        [
            {
                "action": "next_speaker",
                "speaker_ranking": ["chief", "arch"],
                "private_nudge": "Continue.",
                "visible_steering": None,
                "reasoning": "ok",
            }
        ]
    )
    server, port = fake.start_server()
    try:
        runner, store = _make_runner(tmp_path, port)
        assert runner.poll_once(["strategy"]) == []
        # Create a paused discussion whose last_message_id is ahead of a stale resume.
        did = "paused-1"
        store.save_state(
            did,
            {
                "discussion_id": did,
                "stream": "strategy",
                "topic": "Paused Topic",
                "opening_prompt": "Test",
                "spec": {
                    "mode": "explore",
                    "participants": ["chief", "arch"],
                    "min_rounds": 1,
                    "max_turns": 5,
                    "round_one_timeout_seconds": 10,
                    "synthesizer": "chief",
                    "issue_ref": None,
                },
                "phase": "paused",
                "completed_rounds": 1,
                "completed_turns": 2,
                "last_speaker": "arch",
                "last_message_id": 500,
                "transcript": [],
                "created_at": "2026-12-26T00:00:00+00:00",
            },
        )
        watcher = store.load_watcher_state()
        watcher["topics"]["strategy::Paused Topic"] = did
        watcher["stream_cursors"]["strategy"] = 100
        store.save_watcher_state(watcher)

        # Older resume (id < 500) must NOT unpause the discussion.
        fake.add_message(
            "stefan@example.com", "Stefan", "strategy", "Paused Topic", "resume"
        )
        assert runner.poll_once(["strategy"]) == []
        assert store.load_state(did)["phase"] == "paused"

        # Newer stop (id > 500) stops it and advances last_message_id.
        fake._next_msg_id = 510
        stop_id = fake.add_message(
            "stefan@example.com", "Stefan", "strategy", "Paused Topic", "stop"
        )
        updated = runner.poll_once(["strategy"])
        assert len(updated) == 1
        assert updated[0]["phase"] == "stopped"
        assert store.load_state(did)["last_message_id"] == stop_id
    finally:
        server.shutdown()


def test_idle_poll_skips_write_and_preserves_concurrent_topic_mapping(
    tmp_path: Path,
) -> None:
    fake = _FakeServices(
        [
            {
                "action": "next_speaker",
                "speaker_ranking": ["chief", "arch"],
                "private_nudge": "Continue.",
                "visible_steering": None,
                "reasoning": "ok",
            }
        ]
    )
    server, port = fake.start_server()
    try:
        runner, store = _make_runner(tmp_path, port)
        assert runner.poll_once(["strategy"]) == []

        save_calls = 0
        orig_save = store.save_watcher_state

        def _counting_save(state: dict[str, object]) -> None:
            nonlocal save_calls
            save_calls += 1
            orig_save(state)

        store.save_watcher_state = _counting_save  # type: ignore[method-assign]
        # Idle poll with no new messages must not rewrite watcher_state.json.
        assert runner.poll_once(["strategy"]) == []
        assert save_calls == 0

        # Simulate `campo discuss start` registering a topic mapping mid-poll
        # while a new unrelated message advances the stream cursor.
        ext_id = "ext-1"
        store.save_state(
            ext_id,
            {
                "discussion_id": ext_id,
                "stream": "strategy",
                "topic": "External Topic",
                "opening_prompt": "Started via CLI",
                "spec": {
                    "mode": "explore",
                    "participants": ["chief", "arch"],
                    "min_rounds": 1,
                    "max_turns": 5,
                    "round_one_timeout_seconds": 10,
                    "synthesizer": "chief",
                    "issue_ref": None,
                },
                "phase": "paused",
                "completed_rounds": 1,
                "completed_turns": 2,
                "last_speaker": "arch",
                "last_message_id": 10,
                "transcript": [],
                "created_at": "2026-12-26T00:00:00+00:00",
            },
        )
        orig_get = runner.zulip.get_messages

        injected = False

        def _racing_get(*args: object, **kwargs: object) -> list[dict[str, object]]:
            nonlocal injected
            result = orig_get(*args, **kwargs)  # type: ignore[arg-type]
            if not injected:
                injected = True
                store.update_watcher_state(topics={"strategy::External Topic": ext_id})
            return result

        runner.zulip.get_messages = _racing_get  # type: ignore[method-assign]
        noise_id = fake.add_message(
            "stefan@example.com", "Stefan", "strategy", "Other", "casual chat"
        )
        assert runner.poll_once(["strategy"]) == []
        persisted = store.load_watcher_state()
        assert persisted["topics"]["strategy::External Topic"] == ext_id
        assert persisted["stream_cursors"]["strategy"] == noise_id

        # Subsequent human override on the externally registered topic still matches.
        fake.add_message(
            "stefan@example.com", "Stefan", "strategy", "External Topic", "stop"
        )
        stopped = runner.poll_once(["strategy"])
        assert len(stopped) == 1
        assert stopped[0]["discussion_id"] == ext_id
        assert stopped[0]["phase"] == "stopped"
    finally:
        server.shutdown()
