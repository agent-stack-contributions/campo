"""Tests for roundtable trigger parsing, overrides, sanitization, and bounds."""

import pytest

from control_plane.discussions.protocol import (
    ModeratorDecision,
    ParticipantInfo,
    RoundtablePolicy,
    build_roundtable_spec,
    detect_human_override,
    enforce_bounds,
    parse_roundtable_trigger,
    sanitize_bot_mentions,
)

POLICY = RoundtablePolicy(
    default_mode="handoff",
    default_min_rounds=2,
    default_max_turns=12,
    hard_max_turns=20,
    round_one_timeout_seconds=180,
)
TEAM = (
    ParticipantInfo("chief", "Miriam", "lead", "chief@chat.example"),
    ParticipantInfo("arch", "Gideon", "architecture", "arch@chat.example"),
    ParticipantInfo("growth", "Naomi", "growth", "growth@chat.example"),
    ParticipantInfo("design", "Tamar", "designer", "design@chat.example"),
)


def test_trigger_ignores_plain_and_handoff_messages():
    assert (
        parse_roundtable_trigger("Regular PR handoff", policy=POLICY, available=TEAM)
        is None
    )
    assert (
        parse_roundtable_trigger(
            "[roundtable mode=handoff participants=Miriam,Gideon]",
            policy=POLICY,
            available=TEAM,
        )
        is None
    )


def test_trigger_parses_params_and_clamps_bounds():
    spec = parse_roundtable_trigger(
        "[roundtable mode=explore minRounds=2 maxTurns=99 participants=Miriam,Gideon,Naomi issue=SIM-8]\n"
        "Should we launch synthetic robotics data?",
        policy=POLICY,
        available=TEAM,
    )
    assert spec is not None
    assert spec.mode == "explore"
    assert spec.participants == ("chief", "arch", "growth")
    assert spec.min_rounds == 2
    assert spec.max_turns == 20
    assert spec.synthesizer == "chief"
    assert spec.issue_ref == "SIM-8"


def test_trigger_requires_two_participants():
    with pytest.raises(ValueError, match="at least 2"):
        parse_roundtable_trigger(
            "[roundtable mode=red_team participants=Miriam]",
            policy=POLICY,
            available=TEAM,
        )


def test_build_spec_rejects_exceeding_hard_max_and_caps_whole_rounds():
    tight = RoundtablePolicy(
        default_mode="handoff",
        default_min_rounds=1,
        default_max_turns=3,
        hard_max_turns=3,
        round_one_timeout_seconds=180,
    )
    with pytest.raises(ValueError, match="hard_max_turns=3"):
        build_roundtable_spec(
            mode="explore",
            policy=tight,
            available=TEAM,
            params={"participants": "Miriam,Gideon,Naomi"},
        )
    spec = build_roundtable_spec(
        mode="explore",
        policy=POLICY,
        available=TEAM,
        params={
            "participants": "Miriam,Gideon,Naomi",
            "min_rounds": "5",
            "max_turns": "7",
        },
    )
    assert spec.max_turns == 7
    assert spec.min_rounds == 2


def test_openai_compat_moderator_normalizes_v1_endpoint():
    from control_plane.discussions.moderator import OpenAICompatModerator

    plain = OpenAICompatModerator(
        base_url="http://127.0.0.1:8000", api_key="k", model="m"
    )
    with_v1 = OpenAICompatModerator(
        base_url="http://127.0.0.1:8000/v1/", api_key="k", model="m"
    )
    assert plain._endpoint == "http://127.0.0.1:8000/v1/chat/completions"
    assert with_v1._endpoint == "http://127.0.0.1:8000/v1/chat/completions"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("stop", "stop"),
        ("Pause.", "pause"),
        ("wrap up", "wrap_up"),
        ("/wrap-up", "wrap_up"),
        ("moderator: resume", "resume"),
        ("conclude!", "wrap_up"),
        ("Do not stop iterating on the pricing page.", None),
        ("Let's pause and check analytics after lunch.", None),
        ("Please wrap up the CSS refactor before Friday.", None),
    ],
)
def test_detect_human_override(text, expected):
    assert detect_human_override(text) == expected


def test_sanitize_bot_mentions_neutralizes_zulip_pings():
    raw = "I challenge @**Miriam** and @_**Gideon|42** while keeping **bold** text."
    cleaned = sanitize_bot_mentions(raw, ["Miriam", "Gideon"])
    assert "@**" not in cleaned
    assert "@_**" not in cleaned
    assert "**Miriam**" in cleaned
    assert "**Gideon**" in cleaned
    assert "**bold**" in cleaned


def test_enforce_bounds_blocks_premature_close_and_forces_final_synthesis():
    spec = build_roundtable_spec(
        mode="explore",
        policy=POLICY,
        available=TEAM,
        params={
            "participants": "Miriam,Gideon,Naomi",
            "min_rounds": "2",
            "max_turns": "7",
        },
    )
    premature = ModeratorDecision(
        action="close_and_synthesize",
        speaker_ranking=("chief", "arch", "growth"),
        private_nudge="",
        visible_steering="Done early",
        reasoning="everyone agreed",
    )
    blocked = enforce_bounds(
        premature,
        completed_rounds=1,
        completed_turns=3,
        spec=spec,
        last_speaker="arch",
    )
    assert blocked.action == "challenge"
    assert blocked.speaker_ranking[0] != "arch"
    assert blocked.visible_steering is not None
    assert "1 of 2" in blocked.visible_steering

    quiet = enforce_bounds(
        ModeratorDecision(
            action="next_speaker",
            speaker_ranking=("arch", "growth"),
            private_nudge="Test the unit economics.",
            visible_steering="Noisy clutter",
            reasoning="routine turn",
        ),
        completed_rounds=2,
        completed_turns=4,
        spec=spec,
        last_speaker="arch",
    )
    assert quiet.action == "next_speaker"
    assert quiet.visible_steering is None
    assert quiet.speaker_ranking[0] == "growth"

    forced = enforce_bounds(
        ModeratorDecision(
            action="challenge",
            speaker_ranking=("growth", "arch"),
            private_nudge="Keep debating",
            visible_steering="Stale challenge question @**Gideon**",
            reasoning="more to say",
        ),
        completed_rounds=2,
        completed_turns=6,
        spec=spec,
        last_speaker="growth",
    )
    assert forced.action == "close_and_synthesize"
    assert forced.speaker_ranking[0] == "chief"
    assert forced.visible_steering is not None
    assert "Turn budget reached" in forced.visible_steering
    assert "Stale challenge" not in forced.visible_steering
