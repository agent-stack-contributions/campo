"""Tests for operator comment ingestion and trailing overrides on resume."""

from __future__ import annotations

from pathlib import Path

from tests.test_discussions_runner import _FakeServices, _make_runner


def test_resume_ingests_comments_posted_while_paused(tmp_path: Path) -> None:
    fake = _FakeServices(
        [
            {
                "action": "next_speaker",
                "speaker_ranking": ["chief", "arch"],
                "private_nudge": "Challenge the opening assumption.",
                "visible_steering": None,
                "reasoning": "continue before pause",
            },
            {
                "action": "next_speaker",
                "speaker_ranking": ["arch", "chief"],
                "private_nudge": "Address the operator note.",
                "visible_steering": None,
                "reasoning": "continue after resume",
            },
            {
                "action": "close_and_synthesize",
                "speaker_ranking": ["chief", "arch"],
                "private_nudge": "Wrap up.",
                "visible_steering": "Ready to close.",
                "reasoning": "done",
            },
        ]
    )
    server, port = fake.start_server()
    try:
        runner, store = _make_runner(tmp_path, port)
        assert runner.poll_once(["strategy"]) == []
        fake.queued_human_messages.append(("strategy", "Resume Notes", "pause"))
        fake.add_message(
            "stefan@example.com",
            "Stefan",
            "strategy",
            "Resume Notes",
            "[roundtable mode=explore min_rounds=1 max_turns=6] Evaluate sensors",
        )
        paused = runner.poll_once(["strategy"])
        assert len(paused) == 1
        did = paused[0]["discussion_id"]
        assert paused[0]["phase"] == "paused"

        fake.add_message(
            "stefan@example.com",
            "Stefan",
            "strategy",
            "Resume Notes",
            "Prioritize LiDAR reliability over camera cost.",
        )
        fake.add_message(
            "stefan@example.com", "Stefan", "strategy", "Resume Notes", "resume"
        )
        resumed = runner.poll_once(["strategy"])
        assert len(resumed) == 1
        assert resumed[0]["discussion_id"] == did
        assert resumed[0]["phase"] == "closed"
        assert any(
            "LiDAR reliability" in entry["text"]
            for entry in store.load_state(did)["transcript"]
        )
        debate_prompts = [
            p["prompt"]
            for p in fake.hermes_prompts
            if "-t" in p["session_id"] and "synthesis" not in p["session_id"]
        ]
        assert any("LiDAR reliability" in prompt for prompt in debate_prompts)
    finally:
        server.shutdown()


def test_resume_honors_trailing_stop_pause_and_wrap_up(tmp_path: Path) -> None:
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
        assert runner.poll_once(["strategy"]) == []
        cases = [
            ("Trailing Stop", "stop", "stopped", False),
            ("Trailing Pause", "pause", "paused", False),
            ("Trailing Wrap", "wrap up", "closed", True),
        ]
        for topic, trailing, expected_phase, expect_synthesis in cases:
            did = f"paused-{expected_phase}"
            msg_anchor = fake.add_message(
                "stefan@example.com", "Stefan", "strategy", topic, "pause"
            )
            store.save_state(
                did,
                {
                    "discussion_id": did,
                    "stream": "strategy",
                    "topic": topic,
                    "opening_prompt": "Test trailing override",
                    "spec": {
                        "mode": "explore",
                        "participants": ["chief", "arch"],
                        "min_rounds": 1,
                        "max_turns": 6,
                        "round_one_timeout_seconds": 10,
                        "synthesizer": "chief",
                        "issue_ref": None,
                    },
                    "phase": "paused",
                    "completed_rounds": 1,
                    "completed_turns": 2,
                    "last_speaker": "arch",
                    "last_message_id": msg_anchor,
                    "transcript": [],
                    "created_at": "2026-12-26T00:00:00+00:00",
                },
            )
            store.update_watcher_state(topics={f"strategy::{topic}": did})
            fake.add_message(
                "stefan@example.com",
                "Stefan",
                "strategy",
                topic,
                f"Note for {topic}",
            )
            fake.add_message(
                "stefan@example.com", "Stefan", "strategy", topic, "resume"
            )
            fake.add_message(
                "stefan@example.com", "Stefan", "strategy", topic, trailing
            )
            prompt_count_before = len(fake.hermes_prompts)
            result = runner.poll_once(["strategy"])
            assert len(result) == 1
            assert result[0]["phase"] == expected_phase
            saved = store.load_state(did)
            assert any(f"Note for {topic}" in e["text"] for e in saved["transcript"])
            new_prompts = fake.hermes_prompts[prompt_count_before:]
            assert not any("-t" in p["session_id"] for p in new_prompts)
            assert (
                any("synthesis" in p["session_id"] for p in new_prompts)
                is expect_synthesis
            )
    finally:
        server.shutdown()
