"""Exercise the opt-in private MLflow tracking overlay, lifecycle, and doctor."""

import json
from pathlib import Path

import pytest
import yaml
from jinja2 import Environment, FileSystemLoader, select_autoescape
from jsonschema import Draft202012Validator, ValidationError

from control_plane.sandbox import (
    doctor_experiments,
    drain_guest,
    experiments,
    lifecycle,
    release,
    team,
)

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "components/agent-runtime/hermes/hire/profile.compose.yml"
SCHEMA = Draft202012Validator(
    json.loads((ROOT / "config/schemas/sandbox-network.schema.json").read_text())
)


def overlay(directory):
    (directory / "paperclip.env").write_text("")
    raw = team.compose(ROOT, directory, "fixture/hermes:local", directory / "bridge")
    team.register_services(raw, BASE, directory / "team", (11001, 18642, 18643))
    team.register_services(
        raw, BASE, directory / "team", (11002, 18644, 18645), zone="research"
    )
    raw["services"]["slot-11002"]["network_mode"] = "none"
    path = directory / "paperclip.compose.json"
    path.write_text(json.dumps(raw))
    return path


def test_no_config_preserves_main_bytes(tmp_path):
    path = overlay(tmp_path)
    before = path.read_bytes()
    assert not experiments.render(path, tmp_path, ["slot-11001", "slot-11002"], {})
    assert path.read_bytes() == before


def test_schema_and_settings_validation():
    SCHEMA.validate({})
    SCHEMA.validate({"experiments": {"mlflow": False}})
    SCHEMA.validate({"experiments": {"mlflow": True}})
    with pytest.raises(ValidationError):
        SCHEMA.validate({"experiments": {"mlflow": "yes"}})
    with pytest.raises(ValidationError):
        SCHEMA.validate({"experiments": {"extra": True}})

    assert experiments.parse({}, managed=False) == {}
    assert experiments.parse({"experiments": {}}, managed=False) == {
        "experiments": {"mlflow": False}
    }
    with pytest.raises(ValueError, match="true or false"):
        experiments.parse({"experiments": {"mlflow": 1}}, managed=True)
    with pytest.raises(ValueError, match="managed Hermes"):
        experiments.parse({"experiments": {"mlflow": True}}, managed=False)
    parsed = experiments.parse({"experiments": {"mlflow": True}}, managed=True)
    assert parsed == {"experiments": {"mlflow": True}}
    assert experiments.request(parsed) == {"experiments": {"mlflow": True}}


def test_render_enable_zone_isolation_hire_and_disable(tmp_path):
    path = overlay(tmp_path)
    original = json.loads(path.read_text())
    names = ["slot-11001", "slot-11002"]
    payload = {"experiments": {"mlflow": True}}
    assert experiments.render(path, tmp_path, names, payload)
    assert not experiments.render(path, tmp_path, names, payload)

    raw = json.loads(path.read_text())
    services = raw["services"]
    mlflow = services["mlflow"]
    assert mlflow["image"] == experiments.BUILT_IMAGE
    assert mlflow["build"]["dockerfile"] == "mlflow.Dockerfile"
    assert (
        "2cc40b3208991940d824d04f339833a0b69507569012aa5ec545690608602fc0"
        in services["mlflow-init"]["image"]
    )
    assert (
        "2cc40b3208991940d824d04f339833a0b69507569012aa5ec545690608602fc0"
        in (Path(mlflow["build"]["context"]) / "mlflow.Dockerfile").read_text()
    )
    assert mlflow["networks"] == ["team-model"]
    assert "--artifacts-destination" in mlflow["command"]
    assert "--default-artifact-root" not in mlflow["command"]
    assert "--app-name" in mlflow["command"]
    assert "basic-auth" in mlflow["command"]
    assert "--allowed-hosts" in mlflow["command"]
    assert (
        "mlflow:5000"
        in mlflow["command"][mlflow["command"].index("--allowed-hosts") + 1]
    )
    assert "default_permission = EDIT" in (tmp_path / "mlflow-auth.ini").read_text()

    # Private worker gets MLFLOW_TRACKING_*; research worker gets none.
    private_env = services["slot-11001"]["environment"]
    assert private_env["MLFLOW_TRACKING_URI"] == "http://mlflow:5000"
    assert private_env["MLFLOW_TRACKING_USERNAME"] == "slot-11001"
    assert private_env["MLFLOW_TRACKING_PASSWORD"]
    research_env = services["slot-11002"]["environment"]
    assert not any(k.startswith("MLFLOW_") for k in research_env)

    # Hiring a new private worker inherits MLflow tracking env; research hire does not.
    team.register_services(raw, BASE, tmp_path / "team", (11003, 18646, 18647))
    assert (
        raw["services"]["slot-11003"]["environment"]["MLFLOW_TRACKING_USERNAME"]
        == "slot-11003"
    )
    team.register_services(
        raw, BASE, tmp_path / "team", (11004, 18648, 18649), zone="research"
    )
    assert not any(
        k.startswith("MLFLOW_") for k in raw["services"]["slot-11004"]["environment"]
    )

    # Disable restores original compose cleanly.
    assert experiments.render(path, tmp_path, names, {})
    assert json.loads(path.read_text()) == original


def test_lifecycle_and_release_feature_gate():
    old = {"source": "/guest/source"}
    assert (
        lifecycle.update_operation(
            old,
            {"revision": "a", "model": {"name": "m"}},
            {"revision": "a", "model": {"name": "m"}, "experiments": {"mlflow": True}},
        )
        == "model"
    )
    with pytest.raises(RuntimeError, match="experiments"):
        release.check_optional_features(
            lambda _s, feat: feat != "experiments",
            "/src",
            {"experiments": {"mlflow": True}},
            {},
            {},
        )


def test_drain_stops_and_starts_mlflow(tmp_path, monkeypatch):
    marker = tmp_path / "quiesced-containers.json"
    calls = []
    mapping = {
        "server": ["srv-1"],
        "db": ["db-1"],
        "jobs": ["jobs-1"],
        "mlflow": ["mlflow-1"],
    }
    monkeypatch.setattr(drain_guest, "containers", lambda svc: mapping.get(svc, []))
    monkeypatch.setattr(drain_guest, "gateways", lambda: ["gw-1"])
    monkeypatch.setattr(drain_guest, "dashboards", lambda: ["dash-1"])

    def fake_docker(*args: str, **_kw: object) -> str:
        calls.append(args)
        return ""

    monkeypatch.setattr(drain_guest, "docker", fake_docker)
    drain_guest.stop_services(marker, "srv-1")
    saved = json.loads(marker.read_text())
    assert ["mlflow-1"] in saved["start"]
    assert saved["start"].index(["db-1"]) < saved["start"].index(["mlflow-1"])
    assert saved["start"].index(["mlflow-1"]) < saved["start"].index(["gw-1"])


def test_doctor_checks_mlflow_health_and_research_isolation(tmp_path, monkeypatch):
    path = overlay(tmp_path)
    (tmp_path / "team" / team.REGISTRY).write_text(
        json.dumps(
            [
                team.slot_entry((11001, 18642, 18643)),
                team.slot_entry((11002, 18644, 18645)),
            ]
        )
    )
    assert doctor_experiments.results(tmp_path) == []
    experiments.render(
        path, tmp_path, ["slot-11001", "slot-11002"], {"experiments": {"mlflow": True}}
    )
    monkeypatch.setattr(doctor_experiments, "container", lambda _proj, svc: f"c-{svc}")
    responses = iter(["", "blocked"])
    monkeypatch.setattr(
        doctor_experiments, "docker", lambda *_a, **_kw: next(responses)
    )
    results = doctor_experiments.results(tmp_path)
    assert [(r.ok, r.detail) for r in results] == [
        (True, "healthy"),
        (True, "mlflow unreachable from research"),
    ]

    responses = iter(["", "reachable"])
    results_bad = doctor_experiments.results(tmp_path)
    assert results_bad[1].ok is False
    assert "reachable" in results_bad[1].detail


def test_component_mlflow_template_uses_artifacts_destination():
    template_path = (
        ROOT / "components/experiments/mlflow/deploy/templates/mlflow.compose.yml.j2"
    )
    env = Environment(
        loader=FileSystemLoader(template_path.parent),
        autoescape=select_autoescape(),
    )
    env.filters["to_json"] = json.dumps
    rendered = env.get_template(template_path.name).render(
        component_root="/srv/campo/mlflow",
        component={"value": {"port": 5000}},
    )
    parsed = yaml.safe_load(rendered)
    cmd = parsed["services"]["tracking"]["command"]
    assert "--artifacts-destination" in cmd
    assert cmd[cmd.index("--artifacts-destination") + 1] == "/data/artifacts"
    assert "--default-artifact-root" not in cmd
