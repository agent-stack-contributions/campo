"""Doctor compares saved Hermes profiles with Paperclip's effective model choices."""

import subprocess
import sys

import pytest
import yaml

from control_plane.sandbox import (
    doctor,
    doctor_models,
    hermes_dashboard,
    models,
    sync_review,
    team,
)
from tests.test_sandbox_staffing import managed, team_directory


@pytest.mark.parametrize(
    "drift", [None, "model.default", "agent.reasoning_effort", "unreadable"]
)
def test_doctor_checks_ready_profiles_read_only(tmp_path, monkeypatch, drift):
    default = {"name": "default-model", "port": 11434}
    seeded = {"name": "review-model", "port": 11435}
    pooled = {"name": "shared-id", "port": 4000, "reasoning_effort": "medium"}
    directory = team_directory(
        tmp_path,
        {"default": default, "reviewers": seeded, "pool-model": pooled},
        {"review": "seed-id"},
        {"review": "reviewers"},
    )
    agents = [
        managed("pooled-id", "Pooled", metadata={"campoModel": "pool-model"}),
        managed("seed-id", "Seeded"),  # No metadata backfill during doctor.
        managed("default-id", "Default"),
        managed("pending-id", "Pending", lifecycleState="provisioning"),
        managed("retired-id", "Retired", lifecycleState="terminated"),
        managed("external-id", "External", adapterConfig={}),
    ]
    files = {}
    for agent, route in zip(agents[:3], [pooled, seeded, default], strict=True):
        config = models.render({}, route, None, guest=True)
        config["model"]["api_key"] = "fixture-not-for-doctor-output"
        path = tmp_path / agent["id"] / "config.yaml"
        path.parent.mkdir()
        if agent["id"] == "pooled-id" and drift == "model.default":
            config["model"]["default"] = default["name"]
        if agent["id"] == "pooled-id" and drift == "agent.reasoning_effort":
            config["agent"]["reasoning_effort"] = "high"
        path.write_text(
            "model: ["
            if agent["id"] == "pooled-id" and drift == "unreadable"
            else yaml.safe_dump(config)
        )
        files[f"/opt/data/profiles/paperclip-{agent['id']}/config.yaml"] = path

    original = {path: path.read_bytes() for path in files.values()}
    reads = []
    monkeypatch.setattr(hermes_dashboard, "slot_container", lambda _: "worker")

    def docker(*args, data):
        assert args[:5] == (
            "exec",
            "-i",
            "worker",
            "/opt/hermes/.venv/bin/python",
            "-c",
        )
        reads.append(args[-1])
        result = subprocess.run(  # noqa: S603 -- static profile probe from doctor
            [sys.executable, "-c", args[5], str(files[args[-1]])],
            input=data,
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode:
            raise RuntimeError(result.stderr)
        assert "fixture-not-for-doctor-output" not in result.stdout
        return result.stdout

    monkeypatch.setattr(doctor_models, "docker", docker)

    class Paperclip:
        def object(self, path):
            assert path == "/api/projects/p"
            return {"leadAgentId": "external-id"}

        def call(self, path):
            assert path in ("/api/instance/task-drain", "/api/companies/c/agents")
            return {"draining": False} if path.endswith("drain") else agents

    monkeypatch.setattr(
        sync_review,
        "owner",
        lambda _: (Paperclip(), {"companyId": "c", "projectId": "p"}),
    )
    monkeypatch.setattr(team, "admitted_repository", lambda _: None)
    monkeypatch.setattr(doctor, "check_image_results", lambda *a, **k: [])
    results = [r for r in doctor.collect(directory) if r.service == "hermes"]
    assert reads == list(files)
    assert {path: path.read_bytes() for path in files.values()} == original
    assert [r.ok for r in results] == [drift is None, True, True]
    report = doctor.render(results)
    assert "fixture-not-for-doctor-output" not in report
    if drift == "unreadable":
        assert "could not read model settings from config.yaml" in report
    elif drift:
        assert (
            f"config.yaml differs from shared-id (route pool-model): {drift}" in report
        )
    else:
        assert report.endswith("doctor: all 3 checks passed")


def test_missing_catalog_model_fails_before_reading_the_profile(tmp_path):
    directory = team_directory(
        tmp_path, {"default": {"name": "local", "port": 11434}}, {}, {}
    )
    (finding,) = doctor_models.model_results(
        directory, [managed("pooled-id", "Pooled", metadata={"campoModel": "removed"})]
    )
    assert not finding.ok
    assert "campoModel ('removed')" in finding.detail
