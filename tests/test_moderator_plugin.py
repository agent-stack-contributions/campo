"""Tool-free moderator route: request shape, Hermes plugin, rendering and fallback."""

# pylint: disable=protected-access

from __future__ import annotations

import asyncio
import inspect
import io
import json
import sys
import threading
import types
import urllib.error
import urllib.request
from collections.abc import Callable
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from control_plane.discussions.moderator import (
    MODERATOR_SYSTEM_PROMPT,
    ModeratorOutcome,
    ModeratorRequest,
    OpenAICompatModerator,
    fallback_decision,
)
from control_plane.discussions.protocol import ParticipantInfo, RoundtableSpec
from control_plane.host.config import load
from control_plane.host.discussions.config import resolve_moderator_target
from control_plane.host.hermes_plugins import campo_moderator
from control_plane.host.render import render_all
from tests.test_host_discussions import _write_host_yaml

_DECISION = {"action": "next_speaker", "speaker_ranking": ["arch"]}


def _request() -> ModeratorRequest:
    return ModeratorRequest(
        stream="strategy",
        topic="Rollout",
        opening_prompt="How?",
        spec=RoundtableSpec("explore", ("lead", "arch"), 2, 12, 180, "lead"),
        participants=[
            ParticipantInfo("lead", "Miriam", "lead", "l@example.com"),
            ParticipantInfo("arch", "Gideon", "architecture", "a@example.com"),
        ],
        transcript=[],
        completed_rounds=1,
        completed_turns=2,
        last_speaker="lead",
    )


def _fake_gateway(
    monkeypatch: pytest.MonkeyPatch, lean_status: int
) -> list[urllib.request.Request]:
    seen: list[urllib.request.Request] = []

    def urlopen(req: urllib.request.Request, timeout: float) -> io.BytesIO:  # pylint: disable=unused-argument
        seen.append(req)
        if "/campo/" in req.full_url and lean_status != 200:
            raise urllib.error.HTTPError(
                req.full_url, lean_status, "no", Message(), io.BytesIO()
            )
        content = json.dumps(_DECISION)
        return io.BytesIO(
            json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        )

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return seen


def _decide() -> ModeratorOutcome:
    return OpenAICompatModerator(
        base_url="http://127.0.0.1:8642/campo",
        api_key="k",
        model="m",
        full_route_base_url="http://127.0.0.1:8642",
    ).decide(_request())


def test_request_carries_only_the_moderator_prompt_and_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _fake_gateway(monkeypatch, 200)
    assert not _decide().fallback_used
    assert [r.full_url for r in seen] == [
        "http://127.0.0.1:8642/campo/v1/chat/completions"
    ]
    data = seen[0].data
    assert isinstance(data, bytes)
    body = json.loads(data)
    assert "tools" not in body
    system, user = body["messages"]
    assert system == {"role": "system", "content": MODERATOR_SYSTEM_PROMPT}
    assert json.loads(user["content"])["topic"] == "Rollout"


def test_missing_lean_route_uses_the_full_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _fake_gateway(monkeypatch, 404)
    outcome = _decide()
    assert not outcome.fallback_used
    assert seen[-1].full_url == "http://127.0.0.1:8642/v1/chat/completions"
    assert len(seen) == 2


def test_external_url_that_looks_like_the_lean_route_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = load(
        _write_host_yaml(
            tmp_path,
            """  discussions:
    enabled: true
    moderator_url: https://example.invalid/campo/v1
    streams: [strategy]
""",
        )
    )
    target = resolve_moderator_target(config)
    seen = _fake_gateway(monkeypatch, 404)
    outcome = OpenAICompatModerator(
        base_url=target["base_url"],
        api_key="k",
        model=target["model"],
        full_route_base_url=target.get("full_route_base_url"),
    ).decide(_request())
    assert [r.full_url for r in seen] == [
        "https://example.invalid/campo/v1/chat/completions"
    ]
    assert outcome.fallback_used
    assert outcome.decision == fallback_decision(_request(), str(outcome.error))


@pytest.mark.parametrize("status", [401, 502])
def test_other_lean_route_errors_keep_the_fallback_decision(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    seen = _fake_gateway(monkeypatch, status)
    assert _decide().fallback_used
    assert len(seen) == 1


@pytest.mark.parametrize(
    ("moderator", "installed"),
    [
        ("moderator_model: fast-mod", True),
        ("moderator_url: http://127.0.0.1:8000/v1", False),
    ],
)
def test_render_installs_plugin_only_on_the_moderating_profile(
    tmp_path: Path, moderator: str, installed: bool
) -> None:
    config = load(
        _write_host_yaml(
            tmp_path,
            f"""  discussions:
    enabled: true
    {moderator}
    streams: [strategy]
""",
        )
    )
    rendered = render_all(config, systemd_dir=tmp_path / "units")
    manifest = json.loads(Path(rendered["discussions_runtime"]).read_text("utf-8"))
    assert manifest["moderator"]["base_url"].endswith("/campo") is installed
    for profile in config.hermes.profiles:
        home = config.state_dir / "hermes" / profile.id
        rendered_config = yaml.safe_load((home / "config.yaml").read_text("utf-8"))
        enabled = rendered_config.get("plugins", {}).get("enabled", [])
        expected = installed and profile.id == "arch"
        assert ("campo-moderator" in enabled) is expected
        assert (home / "plugins/campo-moderator/__init__.py").exists() is expected
        if expected and profile.model.reasoning_effort:
            assert rendered_config["auxiliary"]["campo_moderator"] == {
                "reasoning_effort": profile.model.reasoning_effort
            }


def _plugin_route(
    monkeypatch: pytest.MonkeyPatch,
    model: Callable[..., Any] | None = None,
) -> tuple[Callable[[str, Any], Any], list[Any], list[str]]:
    """Register the plugin on stand-ins: a caller, the model calls and task names."""
    # Campo does not depend on aiohttp; Hermes provides it at run time.
    web = types.SimpleNamespace(
        json_response=lambda body, status=200: SimpleNamespace(body=body, status=status)
    )
    monkeypatch.setitem(sys.modules, "aiohttp", types.SimpleNamespace(web=web))
    routes: dict[str, Any] = {}
    hooks: dict[str, Any] = {}
    calls: list[Any] = []
    tasks: list[str] = []

    async def acomplete(messages, **kwargs):
        calls.append((messages, kwargs))
        usage = SimpleNamespace(input_tokens=7, output_tokens=2, total_tokens=9)
        return SimpleNamespace(text="{}", model="m", usage=usage)

    campo_moderator.register(
        SimpleNamespace(
            llm=SimpleNamespace(acomplete=model or acomplete),
            register_auxiliary_task=lambda key, **_: tasks.append(key),
            register_platform_handler=hooks.__setitem__,
        )
    )
    adapter = SimpleNamespace(
        _check_auth=lambda request: None if request.key == "k" else "denied"
    )
    app = SimpleNamespace(router=SimpleNamespace(add_post=routes.__setitem__))
    hooks["api_server"](app, adapter)
    handler = routes[campo_moderator.ROUTE]

    def call(key, body):
        async def read():
            return body

        return asyncio.run(handler(SimpleNamespace(key=key, json=read)))

    return call, calls, tasks


def test_plugin_route_checks_the_key_and_sends_no_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call, calls, tasks = _plugin_route(monkeypatch)
    messages = [{"role": "user", "content": "x"}]
    assert call("wrong", {"messages": messages}) == "denied"
    assert call("k", {}).status == 400
    assert not calls
    response = call("k", {"messages": messages})
    assert response.body["usage"]["prompt_tokens"] == 7
    assert calls[0][0] == messages
    assert calls[0][1]["task"] in tasks


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {"messages": None},
        {"messages": []},
        {"messages": [None]},
        {"messages": ["hi"]},
        {"messages": [{"content": "x"}]},
        {"messages": [{"role": "tool", "content": "x"}]},
        {"messages": [{"role": ["user"], "content": "x"}]},
        {"messages": [{"role": "user"}]},
        {"messages": [{"role": "user", "content": None}]},
        {"messages": [{"role": "user", "content": 1}]},
        {"messages": [{"role": "user", "content": [{"type": "text", "text": "x"}]}]},
        {"messages": [{"role": "user", "content": "x"}, None]},
    ],
)
def test_plugin_route_rejects_malformed_messages_without_a_model_call(
    monkeypatch: pytest.MonkeyPatch, body: Any
) -> None:
    call, calls, _ = _plugin_route(monkeypatch)
    assert call("k", body).status == 400
    assert not calls


def test_caller_gives_up_first_and_uses_the_fallback_decision() -> None:
    """A real socket timeout: one request, no retry on the full route."""
    release = threading.Event()
    paths: list[str] = []

    class SlowGateway(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # pylint: disable=invalid-name
            paths.append(self.path)
            release.wait(10)

        def log_message(self, *args: Any) -> None:  # pylint: disable=arguments-differ
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowGateway)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        outcome = OpenAICompatModerator(
            base_url=f"{url}/campo",
            api_key="k",
            model="m",
            timeout_seconds=0.2,
            full_route_base_url=url,
        ).decide(_request())
    finally:
        release.set()
        server.shutdown()
        server.server_close()
    assert outcome.fallback_used
    assert "timed out" in str(outcome.error)
    assert outcome.decision == fallback_decision(_request(), str(outcome.error))
    assert paths == ["/campo/v1/chat/completions"]


def test_plugin_route_cancels_a_model_call_that_outlasts_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cancelled: list[bool] = []

    async def stuck(*_args: Any, **_kwargs: Any) -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    call, _, _ = _plugin_route(monkeypatch, stuck)
    client = inspect.signature(OpenAICompatModerator).parameters["timeout_seconds"]
    assert campo_moderator.DEADLINE_SECONDS < client.default
    monkeypatch.setattr(campo_moderator, "DEADLINE_SECONDS", 0.05)
    assert call("k", {"messages": [{"role": "user", "content": "x"}]}).status == 502
    assert cancelled == [True]


def test_cut_off_reply_from_the_full_route_uses_the_fallback_decision() -> None:
    """404 on the tool-free route, then a short body: two requests, then the fallback."""
    paths: list[str] = []

    class CutOffGateway(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # pylint: disable=invalid-name
            self.rfile.read(int(self.headers["Content-Length"]))
            paths.append(self.path)
            if self.path.startswith("/campo/"):
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"{")
            self.close_connection = True

        def log_message(self, *args: Any) -> None:  # pylint: disable=arguments-differ
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), CutOffGateway)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        outcome = OpenAICompatModerator(
            base_url=f"{url}/campo", api_key="k", model="m", full_route_base_url=url
        ).decide(_request())
    finally:
        server.shutdown()
        server.server_close()
    assert outcome.fallback_used
    assert "IncompleteRead" in str(outcome.error)
    assert paths == ["/campo/v1/chat/completions", "/v1/chat/completions"]


@pytest.mark.parametrize(
    ("extra_zulip", "expected_owner"),
    [
        ("  discussions:\n    enabled: false\n", None),
        (
            "  discussions:\n    enabled: true\n"
            "    moderator_url: http://127.0.0.1:8000/v1\n    streams: [strategy]\n",
            None,
        ),
        (
            "  discussions:\n    enabled: true\n"
            "    moderator_model: strong-lead\n    streams: [strategy]\n",
            "lead",
        ),
    ],
    ids=["disabled", "moderator_url", "moved_profile"],
)
def test_rerender_removes_stale_moderator_plugin(
    tmp_path: Path, extra_zulip: str, expected_owner: str | None
) -> None:
    """Disabling, overriding, or moving moderation must delete stale plugin files."""
    first = load(
        _write_host_yaml(
            tmp_path,
            """  discussions:
    enabled: true
    moderator_model: fast-mod
    streams: [strategy]
""",
        )
    )
    render_all(first, systemd_dir=tmp_path / "units")
    arch_plugin = first.state_dir / "hermes" / "arch" / "plugins" / "campo-moderator"
    assert (arch_plugin / "__init__.py").is_file()

    second = load(_write_host_yaml(tmp_path, extra_zulip))
    render_all(second, systemd_dir=tmp_path / "units")
    assert not arch_plugin.exists()
    if expected_owner is not None:
        owner_plugin = (
            second.state_dir / "hermes" / expected_owner / "plugins" / "campo-moderator"
        )
        assert (owner_plugin / "__init__.py").is_file()
