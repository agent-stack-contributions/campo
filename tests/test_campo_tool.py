"""Exercise the worker executable against a local gateway and real child processes."""

import json
import os
import signal
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest

from control_plane.sandbox import team

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "components/agent-runtime/hermes/hire/campo_tool.py"
KEY = "fixture-grant-secret"
TEAM = "team/a+b"


@pytest.fixture
def gateway():
    calls = []
    key_info = {
        "spend": 0.125,
        "team_id": TEAM,
        "budget_reset_at": "2099-01-02T03:04:05Z",
        "rpm_limit": 12,
        "tpm_limit": 400,
        "litellm_budget_table": {"max_budget": 1.5, "max_parallel_requests": 3},
    }
    team_info = {"team_id": TEAM, "spend": 2.25, "max_budget": 2}
    routes = {
        "/key/info": (200, {"info": key_info, "key": KEY}),
        "/team/info": (200, {"team_info": team_info, "keys": [{"token": KEY}]}),
    }

    class Server(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            calls.append((self.path, self.headers.get("Authorization")))
            status, data = routes.get(urlsplit(self.path).path, (404, {}))
            self.send_response(status)
            self.send_header("Location", "/elsewhere")
            self.send_header("x-litellm-key-remaining-requests-example", "7")
            self.send_header("x-litellm-key-remaining-requests-unsafe", KEY)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Server) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield (
                f"http://127.0.0.1:{server.server_port}",
                calls,
                routes,
                key_info,
                team_info,
            )
        finally:
            server.shutdown()
            thread.join()


def env(url="http://192.168.5.2:4000/v1"):
    return {
        "CAMPO_TOOL_PIPELINE_LLM_URL": url,
        "CAMPO_TOOL_PIPELINE_LLM_KEY": KEY,
        "CAMPO_WORKLOAD_BASE_URL": url,
        "CAMPO_WORKLOAD_API_KEY": KEY,
    }


def cli(*args, environment):
    result = subprocess.run(  # noqa: S603 -- checked-in executable and test commands
        [sys.executable, "-I", str(CLI), *args],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert KEY not in result.stdout + result.stderr
    return result


def test_budget_reads_key_and_team_with_worker_key(gateway):
    origin, calls, _, _, _ = gateway
    result = cli("budget", "pipeline-llm", environment=env(origin + "/pass/score"))
    assert result.returncode == 0
    assert not result.stderr
    assert "spend 0.125, ceiling 1.5, remaining 1.375 USD" in result.stdout
    assert "2099-01-02T03:04:05+00:00" in result.stdout
    assert "spend 2.25, ceiling 2, remaining 0 USD" in result.stdout
    assert "RPM 12, TPM 400, parallel limit 3" in result.stdout
    assert "lowest reported): 7" in result.stdout
    assert "times the cost of one request" in result.stdout
    assert len(calls) == 2
    assert calls[0] == ("/key/info", f"Bearer {KEY}")
    path, auth = calls[1]
    parsed = urlsplit(path)
    assert auth == f"Bearer {KEY}"
    assert parsed.path == "/team/info"
    assert parse_qs(parsed.query) == {"team_id": [TEAM], "key_limit": ["1"]}


def test_default_budget_uses_workload_pair_without_proxy(gateway):
    origin, calls, _, _, _ = gateway
    result = cli(
        "budget",
        environment={
            "CAMPO_WORKLOAD_BASE_URL": origin + "/v1",
            "CAMPO_WORKLOAD_API_KEY": KEY,
            "http_proxy": "http://127.0.0.1:1",
        },
    )
    assert result.returncode == 0
    assert calls[0][1] == f"Bearer {KEY}"


@pytest.mark.parametrize("status", [301, 401, 403, 429, 500])
def test_bad_http_response_is_safe_and_does_not_redirect(gateway, status):
    origin, calls, routes, _, _ = gateway
    routes["/key/info"] = status, {"error": KEY}
    result = cli("budget", environment=env(origin))
    assert result.returncode != 0
    assert not result.stdout
    assert (
        "denied" in result.stderr
        if status in {401, 403}
        else str(status) in result.stderr
    )
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("row", "change"),
    [
        ("key", {"blocked": True}),
        ("key", {"expires": "2000-01-01T00:00:00"}),
        ("key", {"spend": "fixture-grant-secret"}),
        ("key", {"spend": True}),
        ("key", {"spend": float("nan")}),
        ("key", {"budget_reset_at": KEY}),
        ("team", {"team_id": "other"}),
        ("team", {"max_budget": 0}),
    ],
)
def test_budget_never_prints_partial_or_untrusted_data(gateway, row, change):
    origin, _, _, key_info, team_info = gateway
    (key_info if row == "key" else team_info).update(change)
    result = cli("budget", environment=env(origin))
    assert result.returncode != 0
    assert not result.stdout
    assert "campo-tool:" in result.stderr


def test_subscription_with_no_budget_api():
    result = cli(
        "budget",
        "pipeline-llm",
        environment=env() | {"CAMPO_TOOL_PIPELINE_LLM_API": "subscription"},
    )
    assert result.returncode == 0
    assert "no dollar budget" in result.stdout
    assert "429s" in result.stdout


@pytest.mark.parametrize("name", [(), ("pipeline-llm",)])
def test_run_preserves_arguments_and_exit_status_without_changing_caller(name):
    environment = env() | {"OPENAI_BASE_URL": "old-url", "OPENAI_API_KEY": "old-key"}
    before = environment.copy()
    result = cli(
        "run",
        *name,
        "--",
        sys.executable,
        "-c",
        "import os,sys; e=os.environ; sys.exit(34 if "
        "e['OPENAI_BASE_URL']==e['CAMPO_WORKLOAD_BASE_URL'] and "
        "e['OPENAI_API_KEY']==e['CAMPO_WORKLOAD_API_KEY'] and "
        "sys.argv[1:]==['x y', '--flag', ';'] else 99)",
        "x y",
        "--flag",
        ";",
        environment=environment,
    )
    assert result.returncode == 34
    assert not result.stdout
    assert not result.stderr
    assert environment == before


def test_run_uses_named_grant_not_workload_alias():
    environment = env() | {
        "CAMPO_WORKLOAD_BASE_URL": "different",
        "CAMPO_WORKLOAD_API_KEY": "different",
    }
    result = cli(
        "run",
        "pipeline-llm",
        "--",
        sys.executable,
        "-c",
        "import os,sys; e=os.environ; sys.exit(0 if "
        "e['OPENAI_BASE_URL']==e['CAMPO_TOOL_PIPELINE_LLM_URL'] and "
        "e['OPENAI_API_KEY']==e['CAMPO_TOOL_PIPELINE_LLM_KEY'] else 99)",
        environment=environment,
    )
    assert result.returncode == 0


@pytest.mark.parametrize(
    ("args", "code", "diagnostic"),
    [
        (("budget", "missing"), 1, "no usable grant"),
        (("run", "missing", "--", sys.executable), 1, "no usable grant"),
        (("run", "pipeline-llm", sys.executable), 1, "-- command"),
        (("run", "pipeline-llm", "--", "/no-such-campo-command"), 127, "not found"),
        (("budget", KEY), 1, "no usable grant"),
        (("budget", "pipeline_llm"), 1, "lowercase letters"),
    ],
)
def test_errors_do_not_echo_arguments_or_fall_back(args, code, diagnostic):
    result = cli(*args, environment=env())
    assert result.returncode == code
    assert diagnostic in result.stderr


@pytest.mark.parametrize(
    "missing", ["CAMPO_TOOL_PIPELINE_LLM_URL", "CAMPO_TOOL_PIPELINE_LLM_KEY"]
)
def test_half_grant_does_not_use_default(missing):
    environment = env()
    del environment[missing]
    result = cli("budget", "pipeline-llm", environment=environment)
    assert result.returncode == 1
    assert "no usable grant" in result.stderr


@pytest.mark.parametrize(
    "url", [f"http://{KEY}@host", "file:///tmp/key", "http://host:99999"]
)
def test_invalid_url_rejected(url):
    result = cli("budget", environment=env(url))
    assert result.returncode == 1
    assert "invalid gateway URL" in result.stderr


def test_run_returns_signal_exit_status():
    result = cli(
        "run",
        "--",
        sys.executable,
        "-c",
        "import os, signal; os.kill(os.getpid(), signal.SIGTERM)",
        environment=env(),
    )
    assert result.returncode == 128 + signal.SIGTERM


def test_managed_worker_mounts_the_executable_read_only(tmp_path):
    (tmp_path / "paperclip.env").write_text("")
    directory = tmp_path / "team"
    directory.mkdir()
    (directory / team.REGISTRY).write_text(
        json.dumps([team.slot_entry((team.FIRST_UID, team.GATEWAY_PORT, 8655))])
    )
    overlay = team.compose(ROOT, tmp_path, "fixture/hermes:local", tmp_path / "helper")
    worker = overlay["services"][f"slot-{team.FIRST_UID}"]
    assert f"{CLI}:/usr/local/bin/campo-tool:ro" in worker["volumes"]
    assert os.access(CLI, os.X_OK)
    assert CLI.read_text().startswith("#!/opt/hermes/.venv/bin/python -I\n")
