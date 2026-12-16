"""Replay staffing choices through a clean-start sandbox YAML file."""

import argparse
from unittest.mock import Mock

import pytest
from ruamel.yaml import YAML

from control_plane.sandbox import (
    cli,
    lifecycle,
    organization,
    settings,
    staff,
    staffing,
    vault,
)
from tests.test_sandbox_staffing import company


@pytest.mark.parametrize("explicit_options", [False, True])
def test_staff_and_yaml_send_the_same_native_hire(
    tmp_path, monkeypatch, explicit_options
):
    parser = argparse.ArgumentParser()
    cli.staff_commands(parser)
    argv = ["add", "reference", "--identity", "review-agent", "--name", "Reviewer"]
    if explicit_options:
        instructions = tmp_path / "SOUL.md"
        instructions.write_text("Review the work.")
        argv += [
            "--role",
            "reviewers",
            "--access",
            "qa",
            "--seniority",
            "senior",
            "--model",
            "review-model",
            "--instructions",
            str(instructions),
            "--can-hire",
            "--reports-to",
            "lead",
        ]
    request = cli.staff_request(parser.parse_args(argv))
    peer = {"id": request["identity"], "name": request["name"]}
    for key in (
        "role",
        "access",
        "seniority",
        "model",
        "instructions",
        "can_hire",
        "reports_to",
    ):
        if request.get(key):
            peer[key] = request[key]
    path = tmp_path / "sandbox.yml"
    source = {
        "revision": "a" * 40,
        "models": {
            "local": {"name": "local", "port": 4000},
            "review-model": {"name": "review", "port": 4001},
        },
        "default_model": "local",
        "organization": {"lead_instructions": "Coordinate.", "peers": [peer]},
        "files": {"inputs": "datasets", "outputs": "results"},
    }
    yaml = YAML(typ="safe")
    with path.open("w") as stream:
        yaml.dump(source, stream)
    loaded = lifecycle.sandbox_settings(Mock(read=lambda: {}), path)
    saved = settings.applied(loaded)
    assert saved == loaded
    assert saved["organization"]["peers"] == [peer]
    replay = source | {key: saved[key] for key in ("organization", "files")}
    path.write_text(settings.document(replay))
    assert lifecycle.sandbox_settings(Mock(read=lambda: {}), path) == loaded
    assert "review-model" in saved["catalog"]
    assert saved["files"] == {
        "inputs": str(tmp_path / "datasets"),
        "outputs": str(tmp_path / "results"),
    }
    modes = {
        kind: vault.lima_mount(path, kind)["writable"]
        for kind, path in vault.declared(saved)
    }
    assert modes == {"inputs": False, "outputs": True}

    monkeypatch.setattr(staffing, "settle", Mock())
    lead = {
        "id": "new-lead-id",
        "name": "Campo Agent",
        "metadata": {"campoIdentity": "lead"},
    }
    cli_api, yaml_api = company([lead]), company([lead])
    staff.hiring(cli_api, tmp_path, "c", request)
    organization.native_peer(yaml_api, "c", saved["organization"]["peers"][0], tmp_path)
    assert yaml_api.writes == cli_api.writes
    ((endpoint, hire, _),) = yaml_api.writes
    assert endpoint == "/api/companies/c/agent-hires"
    if explicit_options:
        assert hire["role"] == "qa"
        assert hire["reportsTo"] == "new-lead-id"
        assert hire["metadata"]["campoRole"] == "reviewers"
        assert hire["metadata"]["campoSeniority"] == "senior"
        assert hire["metadata"]["campoModel"] == "review-model"
        assert hire["permissions"] == {"canCreateAgents": True, "canAssignTasks": True}
    else:
        assert hire["role"] == "general"
        assert "permissions" not in hire
        assert "instructionsBundle" not in hire


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({"access": {"role": "qa"}}, "access role"),
        ({"seniority": "expert"}, "seniority"),
        ({"reports_to": ["lead"]}, "manager identity"),
        ({"model": "missing"}, "model must name a key"),
        ({"can_hire": "false"}, "boolean can_hire"),
        ({"permissions": {"canCreateAgents": True}}, "unknown fields"),
        ({"mounts": {"inputs": "rw"}}, "unknown fields"),
    ],
)
def test_invalid_peer_settings_fail_before_install(tmp_path, fields, error):
    path = tmp_path / "sandbox.yml"
    path.write_text(
        settings.document(
            {
                "revision": "a" * 40,
                "models": {"local": {"name": "local", "port": 4000}},
                "default_model": "local",
                "organization": {
                    "lead_instructions": "Coordinate.",
                    "peers": [{"id": "review-agent", "name": "Reviewer", **fields}],
                },
            }
        )
    )
    with pytest.raises(ValueError, match=error):
        lifecycle.sandbox_settings(Mock(read=lambda: {}), path)


def test_explicit_can_hire_false_keeps_task_assignment_grant():
    explicit_false = organization.peer_spec(
        {"id": "dev", "name": "Dev", "can_hire": False}
    )
    assert explicit_false["permissions"] == {
        "canCreateAgents": False,
        "canAssignTasks": True,
    }
    omitted = organization.peer_spec({"id": "dev", "name": "Dev"})
    assert "permissions" not in omitted
