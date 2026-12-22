"""The park and wake probe (CAM-521, slice B0) with a fake Docker runner."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from qualification.probes import park_wake as probe

FAKE_TOKEN = "fixture-token-" + "x" * 32
SERVICE = "slot-11001"
UID = 11001
CONTAINER_ID = "a" * 64

FAKE_DOCKER = """#!{python}
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path({root!r})
flags = json.loads((ROOT / "flags.json").read_text()) if (ROOT / "flags.json").exists() else {{}}
args = sys.argv[1:]


def container():
    row = json.loads((ROOT / "container.json").read_text())
    row["State"]["Status"] = "running" if row.pop("_running") else "exited"
    return row


def save(row):
    running = row["State"].pop("Status") == "running"
    row["_running"] = running
    (ROOT / "container.json").write_text(json.dumps(row))


def fail(command):
    print(f"fake {{command}} failed with token={{FAKE_TOKEN}}", file=sys.stderr)
    raise SystemExit(1)


if args[0] == "ps":
    if json.loads((ROOT / "container.json").read_text()).get("_running") or "-aq" in args:
        print("{{FAKE_CONTAINER}}")
    raise SystemExit(0)
if args[0] == "inspect":
    print(json.dumps([container()]))
    raise SystemExit(0)
if args[0] == "stop":
    if flags.get("stop_fail"):
        fail("stop")
    row = json.loads((ROOT / "container.json").read_text())
    row["_running"] = False
    row["State"]["ExitCode"] = flags.get("stop_exit", 0)
    row["State"]["OOMKilled"] = bool(flags.get("oom", False))
    (ROOT / "container.json").write_text(json.dumps(row))
    raise SystemExit(0)
if args[0] == "exec":
    name = Path(args[-1]).name
    path = ROOT / "hermes" / name
    if not path.exists():
        raise SystemExit(44)
    sys.stdout.write(path.read_text())
    raise SystemExit(0)
if args[0] == "compose" and "up" in args:
    if flags.get("up_fail"):
        fail("up")
    row = json.loads((ROOT / "container.json").read_text())
    row["_running"] = True
    row["State"]["StartedAt"] = datetime.now(UTC).isoformat()
    (ROOT / "container.json").write_text(json.dumps(row))
    with (ROOT / "hermes" / "gateway-starts.log").open("a") as handle:
        handle.write(f"{{datetime.now(UTC).timestamp()}}\\n")
    raise SystemExit(0)
fail("unknown " + " ".join(args))
"""

# Keep the fake's placeholder values explicit so braces in its f-string stay readable.
FAKE_DOCKER = FAKE_DOCKER.replace("{python}", sys.executable)
FAKE_DOCKER = FAKE_DOCKER.replace("{{FAKE_CONTAINER}}", CONTAINER_ID)
FAKE_DOCKER = FAKE_DOCKER.replace("{{FAKE_TOKEN}}", FAKE_TOKEN)


class Runner:
    """Files and flags read by the fake Docker executable."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.hermes = root / "hermes"
        self.hermes.mkdir()
        (root / "paperclip").mkdir()
        self.policy = root / "policy.json"
        self.meminfo = root / "meminfo"
        self.meminfo.write_text(
            "MemTotal:       2048000 kB\nMemAvailable:   1024000 kB\n"
        )
        self.exe = root / "docker"
        self.exe.write_text(FAKE_DOCKER.format(root=str(root)))
        self.exe.chmod(self.exe.stat().st_mode | stat.S_IXUSR)
        self.set_state({"desired_state": "running", "session_store": {"status": "ok"}})
        (self.hermes / "gateway-starts.log").write_text("1000.0\n1001.0\n")
        self.save_container()
        self.set_flags({})

    def save_container(self) -> None:
        row = {
            "_running": True,
            "Image": "sha256:image",
            "Config": {"Image": "campo/hermes:test"},
            "State": {
                "Status": "running",
                "ExitCode": 0,
                "OOMKilled": False,
                "StartedAt": "2026-12-22T00:00:00+00:00",
            },
        }
        (self.root / "container.json").write_text(json.dumps(row))

    def set_state(self, state: dict[str, object]) -> None:
        self.state = state
        (self.hermes / "gateway_state.json").write_text(json.dumps(state))

    def set_flags(self, flags: dict[str, object]) -> None:
        (self.root / "flags.json").write_text(json.dumps(flags))

    def configure_port(self, port: int) -> None:
        self.policy.write_text(
            json.dumps(
                {"slots": [{"adminTokenFile": f"dashboard-{UID}", "port": port}]}
            )
        )

    def args(self, *extra: str) -> list[str]:
        return [
            "--worker",
            SERVICE,
            "--home",
            str(self.root),
            "--policy-file",
            str(self.policy),
            "--project-dir",
            str(self.root / "paperclip"),
            "--meminfo",
            str(self.meminfo),
            "--docker",
            str(self.exe),
            "--stop-timeout",
            "1",
            "--wait-timeout",
            "1",
            "--watch-seconds",
            "0.05",
            "--poll-seconds",
            "0.01",
            "--health-wait",
            "0.1",
            *extra,
        ]


@contextmanager
def health_server(status: int = 200) -> Iterator[tuple[int, list[int]]]:
    """A loopback /health stand-in; the list can change its answer mid-test."""
    answers = [status]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(answers[0])
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port, answers
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.fixture
def runner(tmp_path: Path) -> Runner:
    return Runner(tmp_path)


@pytest.fixture
def port(runner: Runner) -> Iterator[int]:
    with health_server() as (port, _answers):
        runner.configure_port(port)
        yield port


def run_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- test runs this checkout with a fake Docker
        [sys.executable, "-m", "qualification.probes.park_wake", *args],
        cwd=Path(__file__).resolve().parent.parent,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": "."},
        check=False,
    )


def run_probe(runner: Runner, *extra: str) -> tuple[int, dict[str, Any], str]:
    result = run_cli(runner.args(*extra))
    report = json.loads(result.stdout) if result.stdout.strip() else {}
    return result.returncode, report, result.stderr


def test_parsing_helpers_ignore_bad_lines_and_redact_secrets() -> None:
    assert probe.parse_gateway_starts("10.5\nnoise\n\n20\n") == [10.5, 20.0]
    raw = {
        "desired_state": "running",
        "updated_at": "then",
        "api_key": "secret-value",
        "nested": {"Authorization": "Bearer " + FAKE_TOKEN},
        "exit_reason": "token=" + FAKE_TOKEN,
    }
    safe = probe.safe_gateway_state(raw)
    assert set(safe) == {"desired_state", "updated_at", "exit_reason"}
    text = json.dumps(safe)
    assert FAKE_TOKEN not in text
    assert "secret-value" not in text
    redacted = probe.redact("Authorization: Bearer " + FAKE_TOKEN)
    assert "REDACTED" in redacted
    assert FAKE_TOKEN not in redacted
    assert FAKE_TOKEN not in probe.redact("password=" + FAKE_TOKEN)
    assert "user:pass" not in probe.redact("http://user:pass@127.0.0.1/health")


def test_safe_state_rejects_non_object_and_keeps_known_fields() -> None:
    with pytest.raises(probe.ProbeError):
        probe.safe_gateway_state([])
    safe = probe.safe_gateway_state(
        {"desired_state": "running", "unknown": "drop", "pid": 7}
    )
    assert safe == {"desired_state": "running", "pid": 7}


def test_happy_path_stops_wakes_and_passes(runner: Runner, port: int) -> None:
    runner.set_state(
        {
            "desired_state": "running",
            "gateway_state": "running",
            "session_store": {"status": "ok"},
            "served_profiles": ["a"],
            "parked_profiles": {},
            "api_key": FAKE_TOKEN,
        }
    )
    code, report, stderr = run_probe(runner)
    assert code == 0, stderr
    assert report["pass"] is True
    assert report["dashboard_calls"] == 0
    assert report["stop"]["killed"] is False
    assert report["wake"]["command"][:3] == [
        str(runner.exe),
        "compose",
        "--project-name",
    ]
    assert "--wait" in report["wake"]["command"]
    assert "--wait-timeout" in report["wake"]["command"]
    assert "--no-build" in report["wake"]["command"]
    assert report["gateway_starts_delta"] == 1
    assert report["health"]["status"] == 200
    assert report["profile_mismatches"] == []
    assert FAKE_TOKEN not in json.dumps(report)


def test_killed_stop_marks_probe_failed_without_recovery_error(
    runner: Runner, port: int
) -> None:
    runner.set_flags({"stop_exit": 137})
    code, report, _stderr = run_probe(runner)
    assert code == 1
    assert report["stop"]["exit_code"] == 137
    assert report["stop"]["killed"] is True
    assert report["pass"] is False
    assert report["checks"]["not_killed"] is False
    assert report["recovery"]["operator_action"] == probe.RECOVERY_ACTION


def test_stop_failure_redacts_docker_output_and_runs_recovery(
    runner: Runner, port: int
) -> None:
    runner.set_flags({"stop_fail": True})
    code, report, stderr = run_probe(runner)
    assert code == 1
    assert "fake stop failed" in report["error"]
    assert FAKE_TOKEN not in json.dumps(report)
    assert FAKE_TOKEN not in stderr
    assert report["recovery"]["up_ok"] is True
    assert report["recovery"]["health_answered"] is True
    assert report["recovery"]["operator_action"] == probe.STOP_FAILED_ACTION


def test_compose_up_failure_is_reported_without_secret(
    runner: Runner, port: int
) -> None:
    runner.set_flags({"up_fail": True})
    code, report, stderr = run_probe(runner)
    assert code == 1
    assert "compose up failed" in report["error"]
    assert report["wake"] is None
    assert report["recovery"]["up_ok"] is False
    assert "fake up failed" in (report["recovery"]["error"] or "")
    assert FAKE_TOKEN not in json.dumps(report) + stderr


def test_health_never_answers_fails_and_records_timings(runner: Runner) -> None:
    with health_server(500) as (port, answers):
        runner.configure_port(port)
        code, report, _stderr = run_probe(runner)
    assert code == 1
    assert answers == [500]
    assert report["pass"] is not True
    assert report["health"]["answered"] is False
    assert report["health"]["status"] == 500
    assert (
        "health" in report["error"]
        or report.get("checks", {}).get("health_answered") is False
    )
    assert report["recovery"] is not None


def test_missing_gateway_state_is_a_clear_failure(runner: Runner, port: int) -> None:
    (runner.hermes / "gateway_state.json").unlink()
    code, report, _stderr = run_probe(runner)
    assert code == 1
    assert report["error"] == "gateway_state.json is missing"
    assert report["baseline"] is None


def test_stop_only_then_wake_only_uses_saved_state(runner: Runner, port: int) -> None:
    state_file = runner.root / "step7.json"
    first = run_cli(runner.args("--stop-only", "--state", str(state_file)))
    assert first.returncode == 0
    saved = json.loads(state_file.read_text())
    assert saved["baseline"]["container_id"] == CONTAINER_ID
    assert len((runner.hermes / "gateway-starts.log").read_text().splitlines()) == 2
    second = run_cli(runner.args("--wake-only", "--state", str(state_file)))
    assert second.returncode == 0, second.stderr
    report = json.loads(second.stdout)
    assert report["phase"] == "wake_only"
    assert report["gateway_starts_delta"] == 1
    assert report["pass"] is True


def test_wake_only_ignores_boolean_exit_code_in_saved_state(
    runner: Runner, port: int
) -> None:
    state_file = runner.root / "step7.json"
    first = run_cli(runner.args("--stop-only", "--state", str(state_file)))
    assert first.returncode == 0
    saved = json.loads(state_file.read_text())
    saved["stop"]["exit_code"] = True
    state_file.write_text(json.dumps(saved))
    second = run_cli(runner.args("--wake-only", "--state", str(state_file)))
    assert second.returncode == 0, second.stderr
    report = json.loads(second.stdout)
    assert report["stop"]["exit_code"] is None


def test_wake_only_requires_state_and_state_is_safe(runner: Runner, port: int) -> None:
    code, _report, stderr = run_probe(runner, "--wake-only")
    assert code == 2
    assert "--wake-only needs --state" in stderr
    state_file = runner.root / "bad.json"
    state_file.write_text("{not json")
    code, _report, stderr = run_probe(runner, "--wake-only", "--state", str(state_file))
    assert code == 2
    assert "state file" in stderr
    assert FAKE_TOKEN not in stderr


def test_worker_must_exist_in_policy_and_name_is_checked(
    runner: Runner, port: int
) -> None:
    runner.policy.write_text(json.dumps({"slots": []}))
    result = run_cli(runner.args())
    assert result.returncode == 2
    assert "not in the team policy" in result.stderr
    bad = run_cli(["--worker", "server"])
    assert bad.returncode == 2
    assert "slot-N" in bad.stderr
