"""End-to-end tests for moderated roundtables against loopback HTTP fakes."""

from __future__ import annotations

import base64
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from control_plane.discussions.clients import (
    HermesEndpoint,
    HermesRunClient,
    PaperclipCrossPoster,
    ZulipBotAuth,
    ZulipDiscussionClient,
    extract_host_header,
)
from control_plane.discussions.moderator import OpenAICompatModerator
from control_plane.discussions.prompts import replay_discussion
from control_plane.discussions.protocol import (
    ParticipantInfo,
    RoundtablePolicy,
    build_roundtable_spec,
)
from control_plane.discussions.runner import (
    ParticipantRuntime,
    RoundtableRunner,
    RunnerOptions,
    RunnerServices,
)
from control_plane.discussions.store import DiscussionStore


class _FakeServices:  # pylint: disable=too-many-instance-attributes
    """In-memory Zulip, Hermes `/v1/runs`, OpenAI moderator, and Paperclip server."""

    def __init__(self, moderator_plan: list[dict[str, Any] | str]) -> None:
        self.lock = threading.Lock()
        self.zulip_messages: list[dict[str, Any]] = []
        self.hermes_prompts: list[dict[str, Any]] = []
        self.hermes_runs: dict[str, dict[str, Any]] = {}
        self.moderator_plan = list(moderator_plan)
        self.moderator_calls = 0
        self.paperclip_comments: list[tuple[str, str]] = []
        self.queued_human_messages: list[tuple[str, str, str]] = []
        self._next_msg_id = 100
        self._next_run_id = 1

    def add_message(
        self, sender_email: str, sender_name: str, stream: str, topic: str, content: str
    ) -> int:
        with self.lock:
            self._next_msg_id += 1
            msg_id = self._next_msg_id
            self.zulip_messages.append(
                {
                    "id": msg_id,
                    "sender_email": sender_email,
                    "sender_full_name": sender_name,
                    "type": "stream",
                    "channel": stream,
                    "subject": topic,
                    "content": content,
                }
            )
            return msg_id

    def handle_get(self, path: str, query: str) -> tuple[int, Any]:
        if path == "/api/v1/messages":
            qs = parse_qs(query)
            anchor = qs.get("anchor", ["newest"])[0]
            narrow = json.loads(qs.get("narrow", ["[]"])[0])
            filters = {item["operator"]: item["operand"] for item in narrow}
            with self.lock:
                stream_filter = filters.get("stream") or filters.get("channel")
                rows = [
                    m
                    for m in self.zulip_messages
                    if (stream_filter is None or m["channel"] == stream_filter)
                    and ("topic" not in filters or m["subject"] == filters["topic"])
                ]
            if anchor != "newest":
                anchor_id = int(anchor)
                rows = [m for m in rows if m["id"] > anchor_id]
            return 200, {"result": "success", "messages": rows}
        if path.startswith("/v1/runs/"):
            run_id = path.rsplit("/", 1)[-1]
            with self.lock:
                return 200, self.hermes_runs[run_id]
        if path == "/api/companies/comp-1/issues":
            return 200, [{"id": "issue-uuid-8", "identifier": "SIM-8"}]
        return 404, {"error": "not found"}

    def _post_zulip(self, raw: str, auth_hdr: str) -> tuple[int, Any]:
        form = parse_qs(raw)
        sender = "bot@chat.example"
        if auth_hdr.startswith("Basic "):
            sender = base64.b64decode(auth_hdr[6:]).decode("utf-8").split(":")[0]
        msg_id = self.add_message(
            sender, sender, form["to"][0], form["topic"][0], form["content"][0]
        )
        return 200, {"result": "success", "id": msg_id}

    def _post_hermes_run(self, raw: str) -> tuple[int, Any]:
        body = json.loads(raw)
        prompt, session_id = body["input"], body["session_id"]
        queued: tuple[str, str, str] | None = None
        with self.lock:
            self._next_run_id += 1
            run_id = f"run-{self._next_run_id}"
            self.hermes_prompts.append(
                {"run_id": run_id, "session_id": session_id, "prompt": prompt}
            )
            if "synthesis" in session_id:
                output = (
                    "1. **Agreed direction**\nShip one small demo.\n\n"
                    "2. **Dissenting and unresolved views**\nGideon questioned cost.\n\n"
                    "3. **Key untested hypotheses**\nBuyer willingness to pay.\n\n"
                    "4. **Cheapest next test or research step**\nInterview 5 buyers."
                )
            elif "-r1-" in session_id:
                output = f"Blind opening from {session_id}; cc @**Gideon** @**Miriam**."
            else:
                output = f"Critique response for {session_id}."
            self.hermes_runs[run_id] = {
                "run_id": run_id,
                "status": "completed",
                "output": output,
                "usage": {"total_tokens": 42},
            }
            if self.queued_human_messages and "-t3-" in session_id:
                queued = self.queued_human_messages.pop(0)
        if queued is not None:
            stream, topic, text = queued
            self.add_message("stefan@example.com", "Stefan", stream, topic, text)
        return 200, {"run_id": run_id, "status": "queued"}

    def _post_moderator(self) -> tuple[int, Any]:
        with self.lock:
            idx = min(self.moderator_calls, len(self.moderator_plan) - 1)
            item = self.moderator_plan[idx]
            self.moderator_calls += 1
        content = item if isinstance(item, str) else json.dumps(item)
        return 200, {
            "choices": [{"message": {"content": content}}],
            "usage": {"total_tokens": 25},
        }

    def handle_post(self, path: str, raw: str, auth_hdr: str) -> tuple[int, Any]:
        if path == "/api/v1/messages":
            return self._post_zulip(raw, auth_hdr)
        if path == "/v1/runs":
            return self._post_hermes_run(raw)
        if path == "/v1/chat/completions":
            return self._post_moderator()
        if path == "/api/auth/sign-in/email":
            return 200, {"ok": True}
        if path == "/api/issues/issue-uuid-8/comments":
            body = json.loads(raw)
            with self.lock:
                self.paperclip_comments.append(("issue-uuid-8", body["body"]))
            return 200, {"id": "c-1"}
        return 404, {"error": "not found"}

    def start_server(self) -> tuple[ThreadingHTTPServer, int]:
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _send(self, code: int, payload: Any) -> None:
                data = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                parsed = urlsplit(self.path)
                self._send(*state.handle_get(parsed.path, parsed.query))

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8") if length else ""
                auth_hdr = self.headers.get("Authorization", "")
                self._send(*state.handle_post(self.path, raw, auth_hdr))

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, port


def _make_runner(
    tmp_path: Path,
    port: int,
    *,
    policy: RoundtablePolicy | None = None,
    human_emails: frozenset[str] | None = None,
    enable_paperclip: bool = True,
) -> tuple[RoundtableRunner, DiscussionStore]:
    base = f"http://127.0.0.1:{port}"
    participants = [
        ParticipantRuntime(
            info=ParticipantInfo("chief", "Miriam", "lead", "chief@chat.example"),
            hermes=HermesEndpoint("chief", base, "k-chief"),
            zulip_auth=ZulipBotAuth("chief@chat.example", "z-chief"),
        ),
        ParticipantRuntime(
            info=ParticipantInfo("arch", "Gideon", "architecture", "arch@chat.example"),
            hermes=HermesEndpoint("arch", base, "k-arch"),
            zulip_auth=ZulipBotAuth("arch@chat.example", "z-arch"),
        ),
    ]
    store = DiscussionStore(tmp_path / "discussions")
    dummy_cred = os.environ.get("FAKE_OWNER_PASS", "test-fixture-value")
    poster = (
        PaperclipCrossPoster(
            api_url=base,
            public_url="https://paperclip.example",
            company_id="comp-1",
            email="stefan@example.com",
            password=dummy_cred,
        )
        if enable_paperclip
        else None
    )
    runner = RoundtableRunner(
        RunnerServices(
            zulip=ZulipDiscussionClient(base),
            hermes=HermesRunClient(poll_interval_seconds=0.01),
            moderator=OpenAICompatModerator(
                base_url=base, api_key="k-mod", model="claude-sonnet-5-6"
            ),
            store=store,
        ),
        participants,
        RunnerOptions(
            policy=policy
            or RoundtablePolicy(
                default_mode="handoff",
                default_min_rounds=2,
                default_max_turns=5,
                hard_max_turns=10,
                round_one_timeout_seconds=10,
                turn_timeout_seconds=10,
            ),
            moderator_poster_auth=ZulipBotAuth("chief@chat.example", "z-chief"),
            human_emails=(
                frozenset({"stefan@example.com"})
                if human_emails is None
                else human_emails
            ),
            paperclip_poster=poster,
        ),
    )
    return runner, store


def test_extract_host_header() -> None:
    assert (
        extract_host_header("https://chat.simienlabs.com", "http://127.0.0.1:8080")
        == "chat.simienlabs.com"
    )
    assert (
        extract_host_header(
            "https://chat.simienlabs.com", "https://chat.simienlabs.com"
        )
        is None
    )


def test_full_three_phase_roundtable_and_replay(tmp_path: Path) -> None:
    plan: list[dict[str, Any] | str] = [
        {
            "action": "next_speaker",
            "speaker_ranking": ["chief", "arch"],
            "private_nudge": "Challenge the scope estimate.",
            "visible_steering": "should be stripped",
            "reasoning": "rotate speaker",
        },
        {
            "action": "close_and_synthesize",
            "speaker_ranking": ["arch", "chief"],
            "private_nudge": "Push harder on buyer demand.",
            "visible_steering": "Hey @**Miriam** challenge this.",
            "reasoning": "try closing early",
        },
        "not valid json at all",
    ]
    fake = _FakeServices(plan)
    server, port = fake.start_server()
    try:
        runner, store = _make_runner(tmp_path, port)
        available = [
            ParticipantInfo("chief", "Miriam", "lead", "chief@chat.example"),
            ParticipantInfo("arch", "Gideon", "architecture", "arch@chat.example"),
        ]
        spec = build_roundtable_spec(
            mode="explore",
            policy=RoundtablePolicy(
                default_mode="handoff",
                default_min_rounds=2,
                default_max_turns=5,
                hard_max_turns=10,
                round_one_timeout_seconds=10,
                turn_timeout_seconds=10,
            ),
            available=available,
            params={"min_rounds": "2", "max_turns": "5", "issue": "SIM-8"},
        )
        result = runner.run_roundtable(
            stream="simienlabs-com",
            topic="Q1 Strategy",
            opening_prompt="Should we lead with robotics sim data?",
            spec=spec,
        )
        assert result["phase"] == "closed"
        assert "1. **Agreed direction**" in result["synthesis"]
        assert len(fake.paperclip_comments) == 1
        assert fake.paperclip_comments[0][0] == "issue-uuid-8"

        r1_prompts = [
            p["prompt"] for p in fake.hermes_prompts if "-r1-" in p["session_id"]
        ]
        assert len(r1_prompts) == 2
        assert all("Blind opening from" not in p for p in r1_prompts)

        contents = [m["content"] for m in fake.zulip_messages]
        assert all("@**Gideon**" not in c and "@**Miriam**" not in c for c in contents)
        assert not any("should be stripped" in c for c in contents)
        assert any("Hold before closing: only 1 of 2" in c for c in contents)

        logs = store.read_turn_logs(result["discussion_id"])
        replay_mod = OpenAICompatModerator(
            base_url=f"http://127.0.0.1:{port}", api_key="k", model="jev-test"
        )
        fake.moderator_calls = 0
        report = replay_discussion(logs, replay_mod)
        assert report["decisions_replayed"] >= 2
        assert 0.0 <= report["action_agreement_rate"] <= 1.0
    finally:
        server.shutdown()


def test_watch_seeds_cursor_and_human_pause_resume_wrap_up(tmp_path: Path) -> None:
    fake = _FakeServices(
        [
            {
                "action": "next_speaker",
                "speaker_ranking": ["chief", "arch"],
                "private_nudge": "Challenge assumptions.",
                "visible_steering": None,
                "reasoning": "continue",
            }
        ]
    )
    fake.add_message(
        "stefan@example.com",
        "Stefan",
        "strategy",
        "Old Topic",
        "[roundtable mode=explore] old historical message",
    )
    server, port = fake.start_server()
    try:
        runner, store = _make_runner(tmp_path, port)
        assert runner.poll_once(["strategy"]) == []
        assert store.list_discussions() == []

        fake.queued_human_messages.append(("strategy", "New Topic", "pause"))
        fake.add_message(
            "stefan@example.com",
            "Stefan",
            "strategy",
            "New Topic",
            "[roundtable mode=red_team min_rounds=2 max_turns=6] Test pricing model",
        )
        updated = runner.poll_once(["strategy"])
        assert len(updated) == 1
        did = updated[0]["discussion_id"]
        assert updated[0]["phase"] == "paused"

        fake.add_message(
            "stefan@example.com",
            "Stefan",
            "strategy",
            "New Topic",
            "Focus the synthesis on German factories.",
        )
        fake.add_message(
            "stefan@example.com", "Stefan", "strategy", "New Topic", "wrap up"
        )
        resumed = runner.poll_once(["strategy"])
        assert len(resumed) == 1
        assert resumed[0]["discussion_id"] == did
        assert resumed[0]["phase"] == "closed"
        assert any(
            "German factories" in entry["text"] for entry in resumed[0]["transcript"]
        )
        synth_prompts = [
            p["prompt"] for p in fake.hermes_prompts if "synthesis" in p["session_id"]
        ]
        assert any("German factories" in prompt for prompt in synth_prompts)
        assert resumed[0]["last_message_id"] > 0
    finally:
        server.shutdown()


def test_wrap_up_followed_by_stop_halts_without_synthesis(tmp_path: Path) -> None:
    fake = _FakeServices(
        [
            {
                "action": "next_speaker",
                "speaker_ranking": ["chief", "arch"],
                "private_nudge": "Keep going.",
                "visible_steering": None,
                "reasoning": "continue",
            }
        ]
    )
    server, port = fake.start_server()
    try:
        runner, store = _make_runner(tmp_path, port)
        assert runner.poll_once(["strategy"]) == []
        fake.queued_human_messages.append(("strategy", "Stop After Wrap", "pause"))
        fake.add_message(
            "stefan@example.com",
            "Stefan",
            "strategy",
            "Stop After Wrap",
            "[roundtable mode=explore min_rounds=2 max_turns=6 issue=SIM-8] Test stop",
        )
        paused = runner.poll_once(["strategy"])
        assert paused[0]["phase"] == "paused"
        did = paused[0]["discussion_id"]

        fake.add_message(
            "stefan@example.com", "Stefan", "strategy", "Stop After Wrap", "wrap up"
        )
        fake.add_message(
            "stefan@example.com", "Stefan", "strategy", "Stop After Wrap", "stop"
        )
        result = runner.poll_once(["strategy"])
        assert len(result) == 1
        assert result[0]["phase"] == "stopped"
        assert store.load_state(did)["phase"] == "stopped"
        assert not any("synthesis" in p["session_id"] for p in fake.hermes_prompts)
        assert fake.paperclip_comments == []
    finally:
        server.shutdown()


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
