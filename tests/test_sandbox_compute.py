"""Exercise the queue overlay and credential-free doctor reporting."""

import json
from pathlib import Path

import pytest

from control_plane.sandbox import compute, doctor_compute, team

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "components/agent-runtime/hermes/hire/profile.compose.yml"


def overlay(directory):
    (directory / "paperclip.env").write_text("")
    raw = team.compose(ROOT, directory, "fixture/hermes:local", directory / "bridge")
    team.register_services(raw, BASE, directory / "team", (11001, 18642, 18643))
    team.register_services(raw, BASE, directory / "team", (11002, 18644, 18645))
    raw["services"]["slot-11002"]["network_mode"] = "none"
    path = directory / "paperclip.compose.json"
    path.write_text(json.dumps(raw))
    return path


def test_no_config_preserves_main_bytes(tmp_path):
    path = overlay(tmp_path)
    # Keep the exact serialized bytes outside the JSON formatter's scope.
    expected = (ROOT / "tests/fixtures/compute-off.txt").read_bytes()
    root = str(ROOT).encode()
    private = str(tmp_path).encode()
    assert (
        path.read_bytes().replace(root, b"@SOURCE@").replace(private, b"@PRIVATE@")
        == expected
    )
    assert not compute.render(path, ROOT, ["slot-11001", "slot-11002"], {}, None)
    assert (
        path.read_bytes().replace(root, b"@SOURCE@").replace(private, b"@PRIVATE@")
        == expected
    )


def test_render_enable_opt_out_hire_and_disable(tmp_path):
    path = overlay(tmp_path)
    original = json.loads(path.read_text())
    names = ["slot-11001", "slot-11002"]
    payload = {"compute": {"runner_cpus": 3}}
    assert compute.render(path, ROOT, names, payload, [("inputs", tmp_path / "inputs")])
    assert not compute.render(
        path, ROOT, names, payload, [("inputs", tmp_path / "inputs")]
    )
    raw = json.loads(path.read_text())
    services = raw["services"]
    jobs = services["jobs"]
    assert jobs["user"] == "11000:11000"
    assert jobs["cpus"] == 3
    assert jobs["networks"] == ["team-model"]
    assert any(line.endswith(":ro") and "inputs" in line for line in jobs["volumes"])
    for name in names:
        assert services[name]["cpus"] == 1
    assert not any(
        compute.CHANNEL in str(bind) for bind in services[names[1]]["volumes"]
    )
    assert f"jobs-channel:{compute.CHANNEL}:ro" in services[names[0]]["volumes"]
    team.register_services(raw, BASE, tmp_path / "team", (11003, 18646, 18647))
    assert raw["services"]["slot-11003"]["cpus"] == 1
    assert (
        f"jobs-channel:{compute.CHANNEL}:ro" in raw["services"]["slot-11003"]["volumes"]
    )
    assert compute.render(path, ROOT, names, {"compute": {"runner_cpus": None}}, None)
    services = json.loads(path.read_text())["services"]
    assert all("cpus" not in services[name] for name in (*names, "jobs"))
    assert compute.render(path, ROOT, names, {}, None)
    assert json.loads(path.read_text()) == original


def test_validate_and_prepare_guest_request():
    assert compute.parse({}, 1, managed=False) == {}
    with pytest.raises(ValueError, match="at least two"):
        compute.parse({"compute": {"queue": True}}, 1, managed=True)
    with pytest.raises(ValueError, match="private networking"):
        compute.parse(
            {"compute": {"queue": True}, "internet_access": True}, 3, managed=True
        )
    with pytest.raises(ValueError, match="true or false"):
        compute.parse({"compute": {"queue": 1}}, 3, managed=True)
    vm = {"vm": {"cpus": 1}}
    config = compute.parse(
        {"compute": {"queue": True, "cpu_limits": False}}, 1, managed=True
    )
    assert compute.request(vm | config) == {"compute": {"runner_cpus": None}}


def test_doctor_only_reports_counts(tmp_path, monkeypatch):
    path = overlay(tmp_path)
    monkeypatch.setattr(doctor_compute, "container", lambda *_: "runner")
    assert doctor_compute.results(tmp_path) == []
    compute.render(path, ROOT, ["slot-11001"], {"compute": {"runner_cpus": 2}}, None)
    responses = iter(
        [
            json.dumps(
                {
                    "tasks": {
                        "0": {"status": {"Queued": {}}, "command": "do not report"},
                        "1": {"status": "Running"},
                    }
                }
            ),
            "usage_usec 42\nthrottled_usec 123\n",
        ]
    )
    monkeypatch.setattr(doctor_compute, "docker", lambda *a, **kw: next(responses))
    assert [result.detail for result in doctor_compute.results(tmp_path)] == [
        "1 queued",
        "123",
    ]
