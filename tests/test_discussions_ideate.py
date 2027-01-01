"""Check product ideation and moderator steering in live and replayed rounds."""

import json
from pathlib import Path

import pytest

from control_plane.discussions.moderator import MAX_ENTRY_CHARS, OpenAICompatModerator
from control_plane.discussions.prompts import replay_discussion
from control_plane.discussions.protocol import ParticipantInfo, RoundtablePolicy
from tests.test_discussions_runner import _FakeServices, _make_runner
from tests.test_host_discussions import _write_host_yaml


@pytest.mark.parametrize("mode", ["explore", "red_team", "converge", "ideate"])
def test_redirect_and_replay(tmp_path: Path, mode: str) -> None:
    from control_plane.discussions.protocol import parse_roundtable_trigger

    public = "Which buyer needs this product?"
    private = "Show a demo that beats the competing product."
    pivot = {
        "action": "pivot_topic",
        "speaker_ranking": ["arch", "chief"],
        "private_nudge": private,
        "visible_steering": public,
        "reasoning": "Invented thresholds displaced the buyer question.",
    }
    fake = _FakeServices([pivot, {**pivot, "action": "close_and_synthesize"}])
    gate = "Set a 73% pass threshold for each of five approval gates."
    fake.opening_reply = "Buyer needs: " + "compare routes. " * 140 + gate
    server, port = fake.start_server()
    try:
        runner, store = _make_runner(tmp_path, port)
        spec = parse_roundtable_trigger(
            f"[roundtable mode={mode} participants=Miriam,Gideon max_turns=5]",
            policy=RoundtablePolicy(),
            available=[
                ParticipantInfo("chief", "Miriam", "lead", "chief@chat.example"),
                ParticipantInfo("arch", "Gideon", "architecture", "arch@chat.example"),
            ],
        )
        assert spec is not None
        assert spec.mode == mode
        result = runner.run_roundtable(
            stream="strategy",
            topic="Products",
            opening_prompt="What should we build?",
            spec=spec,
        )
        prompts = [item["prompt"] for item in fake.hermes_prompts]
        assert private in prompts[2]
        assert any(public in post["content"] for post in fake.zulip_messages)
        if mode == "ideate":
            assert all("3-4 distinct" in prompt for prompt in prompts)
            assert "Demos to show buyers" in prompts[-1]
            assert "Cheapest next test" not in prompts[-1]
        else:
            assert "Cheapest next test" in prompts[-1]
        logs = store.read_turn_logs(result["discussion_id"])
        first = next(row for row in logs if row["event"] == "moderator_decision")
        assert first["enforced_decision"]["action"] == "pivot_topic"
        fake.moderator_calls = 0
        moderator = OpenAICompatModerator(
            base_url=f"http://127.0.0.1:{port}", api_key="k", model="replay"
        )
        report = replay_discussion([first], moderator)
        assert report["comparisons"][0]["replay_action"] == "pivot_topic"
        assert fake.moderator_messages[-1] == fake.moderator_messages[0]
        system, snapshot = fake.moderator_messages[-1]
        payload = json.loads(snapshot["content"])
        assert payload["mode"] == mode
        excerpt = payload["transcript"][0]["text"]
        assert len(excerpt) <= MAX_ENTRY_CHARS
        assert excerpt.startswith("Buyer needs:")
        assert excerpt.endswith(gate)
        assert first["request"]["transcript"][0]["text"] == fake.opening_reply
        assert 'choose "pivot_topic"' in system["content"]
        assert "arbitrary pass thresholds" in system["content"]
        assert "market evidence or a demo" in system["content"]
    finally:
        server.shutdown()


def test_start_ideate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from control_plane.host.discussions import cli

    cfg = _write_host_yaml(
        tmp_path,
        """  discussions:
    enabled: true
    moderator_model: fast-mod
    streams: [strategy]
""",
    )
    runner = Mock()
    runner.run_roundtable.return_value = {}
    monkeypatch.setattr(cli, "_build_runner", lambda manifest: (runner, []))
    args = cli._build_parser().parse_args(
        [
            "start",
            str(cfg),
            "--stream",
            "strategy",
            "--topic",
            "Products",
            "--prompt",
            "What should we build?",
            "--mode",
            "ideate",
        ]
    )
    assert cli._cmd_start(args) == 0
    assert runner.run_roundtable.call_args.kwargs["spec"].mode == "ideate"
