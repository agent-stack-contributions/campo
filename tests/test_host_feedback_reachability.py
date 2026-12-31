"""Tests for the doctor check that a Hermes container can reach the feedback bridge."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from control_plane.common.constants import CheckResult
from control_plane.host import cli, config
from control_plane.host.feedback import reachability
from tests.test_host_feedback import _feedback, _write_host

GATEWAY = "172.17.0.1"
NETWORK_ID = "0123456789abcdef0123456789abcdef"
HEALTHY = '{"status": "ok"}\n200'
TIMED_OUT = (28, "\n000", "curl: (28) Connection timed out after 5001 milliseconds")

Answer = tuple[int, str, str]


class FakeDocker:
    """Answer the docker commands the check runs, without a Docker daemon."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.ps: Answer = (0, "hermes-lead\n", "")
        self.curl: Answer = (0, HEALTHY, "")
        self.hosts: Answer = (0, f"{GATEWAY} STREAM host.docker.internal\n", "")
        self.network: Answer = (0, self.network_json(), "")
        self.error: Exception | None = None

    @staticmethod
    def network_json(options: dict[str, str] | None = None) -> str:
        return json.dumps(
            [
                {
                    "Id": NETWORK_ID,
                    "Options": options,
                    "IPAM": {"Config": [{"Subnet": "172.20.0.0/16"}]},
                }
            ]
        )

    def run(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs["timeout"] > reachability.CURL_TIMEOUT_SECONDS
        self.calls.append(args)
        if self.error is not None:
            raise self.error
        if "network" in args:
            answer = self.network
        elif "ps" in args:
            answer = self.ps
        elif "getent" in args:
            answer = self.hosts
        else:
            assert "curl" in args
            answer = self.curl
        return subprocess.CompletedProcess(args, *answer)


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    fake = FakeDocker()
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(subprocess, "run", fake.run)
    _listening(monkeypatch, True)
    return fake


def _listening(monkeypatch: pytest.MonkeyPatch, value: bool) -> None:
    monkeypatch.setattr(reachability, "tcp_open", lambda _host, _port: value)


def _config(
    tmp_path: Path, *, runtime: str = "container", listen_host: str = GATEWAY
) -> config.HostConfig:
    loaded = config.load(
        _write_host(
            tmp_path, _feedback(tmp_path), runtime=runtime, listen_host=listen_host
        )
    )
    compose = loaded.state_dir / "hermes" / "compose.yaml"
    compose.parent.mkdir(parents=True, exist_ok=True)
    compose.write_text("services: {}\n", encoding="utf-8")
    return loaded


def _check(loaded: config.HostConfig) -> CheckResult:
    (result,) = reachability.doctor_feedback_reachability(loaded)
    assert result.component == "feedback"
    assert result.check == "bridge reachable from Hermes container"
    return result


def test_passes_when_an_allowed_container_gets_the_health_answer(
    tmp_path: Path, docker: FakeDocker
) -> None:
    docker.ps = (0, "hermes-reviewer\nhermes-lead\n", "")
    result = _check(_config(tmp_path))
    assert result.ok
    assert result.detail == "HTTP 200 from hermes-lead"
    probe = docker.calls[-1]
    # The reviewer may not use feedback, so its container is not a valid witness.
    assert probe[probe.index("exec") + 1 : probe.index("curl")] == ["-T", "hermes-lead"]
    assert probe[-1] == "http://host.docker.internal:8765/health"


def test_blocked_container_gets_the_network_and_a_lasting_rule(
    tmp_path: Path, docker: FakeDocker
) -> None:
    docker.curl = TIMED_OUT
    result = _check(_config(tmp_path))
    assert not result.ok
    for expected in (
        "Connection timed out",
        f"{GATEWAY}:8765",
        "campo-host-dev-vm",
        "br-0123456789ab",
        "172.20.0.0/16",
    ):
        assert expected in result.detail
    assert (
        f"sudo ufw allow in on br-+ to {GATEWAY} port 8765 proto tcp`. It survives"
        in result.fix
    )
    assert "br-0123456789ab or its subnet alone" in result.fix


def test_rule_uses_a_fixed_interface_name(tmp_path: Path, docker: FakeDocker) -> None:
    docker.curl = TIMED_OUT
    options = {reachability.BRIDGE_NAME_OPTION: "campo0"}
    docker.network = (0, docker.network_json(options), "")
    result = _check(_config(tmp_path))
    assert "interface campo0" in result.detail
    assert "allow in on campo0 to" in result.fix


@pytest.mark.parametrize("answer", [(1, "[]\n", "not found"), (0, "not json", "")])
def test_unreadable_network_is_reported_as_unknown(
    tmp_path: Path, docker: FakeDocker, answer: Answer
) -> None:
    docker.curl = TIMED_OUT
    docker.network = answer
    result = _check(_config(tmp_path))
    assert not result.ok
    assert "interface unknown" in result.detail
    assert "br-+" in result.fix


def test_wrong_listen_address_is_named_before_the_firewall(
    tmp_path: Path, docker: FakeDocker
) -> None:
    docker.curl = (7, "\n000", "curl: (7) Failed to connect")
    docker.hosts = (0, f"fd00::1 STREAM x\n{GATEWAY} STREAM x\n", "")
    loaded = _config(tmp_path)
    cfg = replace(
        loaded,
        hermes=replace(loaded.hermes, listen_host="127.0.0.1"),
        feedback=replace(loaded.feedback, listen_host="127.0.0.1"),
    )
    result = _check(cfg)
    assert "not the listen address" in result.detail
    assert result.fix.startswith(f"Set hermes.listen_host to {GATEWAY}")
    assert f"to {GATEWAY} port 8765" in result.fix


def test_stopped_bridge_is_not_blamed_on_the_firewall(
    tmp_path: Path, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker.curl = TIMED_OUT
    _listening(monkeypatch, False)
    result = _check(_config(tmp_path))
    assert not result.ok
    assert f"not listening on the host at {GATEWAY}:8765" in result.detail
    assert "campo-feedback-dev-vm.service" in result.fix
    assert "ufw" not in result.fix


@pytest.mark.parametrize(
    ("answer", "detail"),
    [
        ((0, "hello\n200", ""), "unexpected answer"),
        ((0, '{"status": "ok"}\n503', ""), "HTTP 503"),
        ((6, "\n000", "curl: (6) Could not resolve host"), "cannot resolve"),
    ],
)
def test_other_failures_do_not_suggest_a_firewall_rule(
    tmp_path: Path, docker: FakeDocker, answer: Answer, detail: str
) -> None:
    docker.curl = answer
    result = _check(_config(tmp_path))
    assert not result.ok
    assert detail in result.detail
    assert "ufw" not in result.fix


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"ps": (1, "", "Cannot connect to the Docker daemon")}, "Cannot connect"),
        ({"ps": (0, "hermes-reviewer\n", "")}, "no Hermes container"),
        ({"ps": (0, "", "")}, "no Hermes container"),
        # Docker's own exit code 7 or 28 must not read as a curl network error.
        ({"curl": (28, "", "container stopped")}, "curl did not run"),
        ({"curl": (127, "", "curl: executable file not found")}, "curl did not run"),
        ({"error": subprocess.TimeoutExpired("docker", 20)}, "did not answer"),
        ({"error": PermissionError("denied")}, "could not be started"),
    ],
)
def test_could_not_check_is_never_a_pass(
    tmp_path: Path, docker: FakeDocker, change: dict[str, Any], reason: str
) -> None:
    for name, value in change.items():
        setattr(docker, name, value)
    result = _check(_config(tmp_path))
    assert not result.ok
    assert result.detail.startswith("could not check: ")
    assert reason in result.detail
    assert result.fix


def test_could_not_check_without_docker_or_compose_file(
    tmp_path: Path, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded = _config(tmp_path)
    (loaded.state_dir / "hermes" / "compose.yaml").unlink()
    assert _check(loaded).detail.startswith("could not check: missing ")
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    assert _check(loaded).detail == "could not check: docker not found on PATH"
    assert not docker.calls


def test_host_runtime_and_disabled_feedback_do_not_call_docker(
    tmp_path: Path, docker: FakeDocker
) -> None:
    host = _config(tmp_path, runtime="host", listen_host="127.0.0.1")
    disabled = config.load(_write_host(tmp_path, None, runtime="container"))
    assert not reachability.doctor_feedback_reachability(host)
    assert not reachability.doctor_feedback_reachability(disabled)
    assert not docker.calls


def test_doctor_lists_the_check_next_to_gitleaks(
    tmp_path: Path, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker.curl = TIMED_OUT
    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "ok"))
    monkeypatch.setattr(cli, "_tcp_open", lambda *_args: True)
    monkeypatch.setattr(cli, "check_systemd_linger", lambda: None)
    for name in (
        "_doctor_profile_env_files",
        "_doctor_paperclip_profiles",
        "doctor_discussions",
        "doctor_scorecard",
        "doctor_internal_tls",
        "doctor_hiring",
        "doctor_storage",
    ):
        monkeypatch.setattr(cli, name, lambda _cfg: [])
    results = cli.run_doctor(_config(tmp_path))
    checks = [item.check for item in results if item.component == "feedback"]
    assert checks == ["gitleaks binary", reachability.CHECK_NAME]
