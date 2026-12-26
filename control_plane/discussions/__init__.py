"""Moderated multi-agent roundtable discussions over Zulip and Hermes.

Coordinates structured strategy, architecture, product, and design discussions
with a blind opening round, sequential moderated turns, deterministic round and
turn limits, immediate human override commands, and a mandatory four-section
closing summary. Routine operational handoffs stay untouched.
"""

from control_plane.discussions.moderator import (
    ModeratorBackend,
    ModeratorOutcome,
    ModeratorRequest,
    OpenAICompatModerator,
)
from control_plane.discussions.protocol import (
    DEFAULT_HARD_MAX_TURNS,
    DEFAULT_MAX_TURNS,
    DEFAULT_MIN_ROUNDS,
    DEFAULT_MODE,
    DEFAULT_ROUND_ONE_TIMEOUT_SECONDS,
    DEFAULT_TURN_TIMEOUT_SECONDS,
    DISCUSSION_MODES,
    MODERATOR_ACTIONS,
    MODERATOR_LABEL,
    ModeratorDecision,
    ParticipantInfo,
    RoundtablePolicy,
    RoundtableSpec,
    TranscriptEntry,
    detect_human_override,
    enforce_bounds,
    parse_roundtable_trigger,
    sanitize_bot_mentions,
)
from control_plane.discussions.store import DiscussionStore

__all__ = [
    "DEFAULT_HARD_MAX_TURNS",
    "DEFAULT_MAX_TURNS",
    "DEFAULT_MIN_ROUNDS",
    "DEFAULT_MODE",
    "DEFAULT_ROUND_ONE_TIMEOUT_SECONDS",
    "DEFAULT_TURN_TIMEOUT_SECONDS",
    "DISCUSSION_MODES",
    "MODERATOR_ACTIONS",
    "MODERATOR_LABEL",
    "DiscussionStore",
    "ModeratorBackend",
    "ModeratorDecision",
    "ModeratorOutcome",
    "ModeratorRequest",
    "OpenAICompatModerator",
    "ParticipantInfo",
    "RoundtablePolicy",
    "RoundtableSpec",
    "TranscriptEntry",
    "detect_human_override",
    "enforce_bounds",
    "parse_roundtable_trigger",
    "sanitize_bot_mentions",
]
