"""Exercise the sandbox's native team configuration without starting services."""

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from sandbox import capacity, forge, install, team
from sandbox import guest as sandbox_guest
from sandbox.services import Api, ApiError


def test_team_starts_empty_and_keeps_registered_workers_isolated(tmp_path):
    source = Path(__file__).resolve().parents[1]
    bridge = tmp_path / "paperclip" / "task-helper"
    env = tmp_path / "paperclip.env"
    env.write_text("UNCHANGED=fixture\n")
    empty = team.compose(source, tmp_path, "fixture/hermes:local", bridge)
    assert list(empty["services"]) == ["server"]
    registered = [(11001, 18642, 18643), (11002, 18644, 18645)]
    registry = tmp_path / "team" / team.REGISTRY
    registry.write_text(json.dumps([team.slot_entry(slot) for slot in registered]))
    overlay = team.compose(source, tmp_path, "fixture/hermes:local", bridge)
    assert team.compose(source, tmp_path, "fixture/hermes:local", bridge) == overlay
    assert env.read_text().count("HERMES_PROFILE_IMAGE=") == 1
    assert f"PAPERCLIP_TASK_BRIDGE_DIR={bridge}" in env.read_text().splitlines()
    overlay["services"]["server"]["image"] = "fixture/paperclip:local"
    overlay["networks"]["gateways"] = {"external": True}
    composition = tmp_path / "compose.json"
    composition.write_text(json.dumps(overlay))
    result = subprocess.run(  # noqa: S603 -- native Compose receives only a synthetic fixture
        [  # noqa: S607 -- pinned Compose CLI
            "docker-compose",
            "--env-file",
            str(env),
            "-f",
            str(composition),
            "config",
            "--format",
            "json",
        ],
        capture_output=True,
        check=True,
        timeout=20,
    )
    rendered = json.loads(result.stdout)
    services = rendered["services"]
    assert services["server"]["environment"]["CAMPO_FORGEJO_ACCESS_POLICY_FILE"] == (
        "/etc/paperclip/forgejo-agent-access.json"
    )
    stores = set()
    for uid, _, _ in registered:
        slot = f"slot-{uid}"
        worker = services[slot]
        dashboard = services[slot + "-dashboard"]
        worker_mounts = {
            mount["target"]: mount["source"] for mount in worker["volumes"]
        }
        dashboard_mounts = {
            mount["target"]: mount["source"] for mount in dashboard["volumes"]
        }
        assert worker["restart"] == dashboard["restart"] == "unless-stopped"
        assert worker["environment"]["HERMES_UID"] == str(uid)
        assert worker["depends_on"].keys() == {slot + "-store", "server"}
        assert "/run/secrets/hermes-admin" not in worker_mounts
        assert "/etc/paperclip" not in worker_mounts
        bridge_mount = next(
            mount
            for mount in worker["volumes"]
            if mount["target"] == "/opt/native-hire/task-helper"
        )
        assert bridge_mount["source"] == str(bridge)
        assert bridge_mount["read_only"] is True
        assert worker_mounts["/opt/data"] == dashboard_mounts["/opt/data"]
        assert worker_mounts["/opt/data"] not in stores
        stores.add(worker_mounts["/opt/data"])


def test_managed_policy_keeps_slots_private_and_admits_reporting_line(tmp_path):
    team.configure(tmp_path, "fixture-company", "fixture-project", 53100, {"model": {}})
    policy = json.loads((tmp_path / "hermes-profile-policy.json").read_text())
    assert policy["allowReportingLineHires"] is True
    assert policy["paperclipApiUrl"] == "http://127.0.0.1:53100"
    assert policy["projectId"] == "fixture-project"
    assert policy["slots"] == []


def test_capacity_grows_and_retries_without_changing_hire_policy(tmp_path, monkeypatch):
    directory = tmp_path / "team"
    directory.mkdir()
    original = team.slot_entry((11001, 18642, 9119))
    policy = directory / team.POLICY
    policy.write_text(
        json.dumps({"slots": [original], "paperclipApiUrl": "http://127.0.0.1:18644"})
    )
    digest_input = policy.read_bytes()
    deploy = Mock()
    monkeypatch.setattr(capacity, "deploy", deploy)

    for target in (2, 2, 3, 4):
        capacity.grow(tmp_path, tmp_path, tmp_path, target)

    assert deploy.call_count == 3
    assert policy.read_bytes() == digest_input
    slots = team.slots(tmp_path)
    assert len(slots) == 4
    ports = [port for _, gateway, dashboard in slots for port in (gateway, dashboard)]
    assert len(set(ports)) == 8
    assert 18644 not in ports
    assert slots[0] == (11001, 18642, 9119)


def test_first_repository_uses_team_and_later_import_uses_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(forge, "PRIVATE", tmp_path)
    directory = tmp_path / "team"
    directory.mkdir()
    (directory / "hermes-profile-policy.json").write_text("{}")
    api = Mock(spec=Api)
    api.object.side_effect = [
        ApiError("/api/v1/repos/owner/example", 404),
        {
            "visibility": "private",
            "description": "Campo sandbox managed repository access",
        },
    ]

    first = forge.admission(api, "example", "seed", importing=True)
    assert first.route == "/api/v1/repos/campo-team/example"
    assert [call.args[0] for call in api.object.call_args_list] == [
        "/api/v1/repos/owner/example",
        "/api/v1/orgs/campo-team",
    ]
    (directory / "forgejo-agent-access.json").write_text(
        json.dumps({"companies": {"company": {"project": {"repo": "example"}}}})
    )

    api.reset_mock()
    second = forge.admission(api, "additional", "seed", importing=True)
    assert second.route == "/api/v1/repos/owner/additional"
    api.object.assert_not_called()
    exported = forge.admission(api, "example", "seed", importing=False)
    assert exported.route == first.route
    api.object.assert_not_called()


@pytest.mark.parametrize("importing", [True, False])
def test_legacy_import_keeps_owner_with_empty_team_policy(
    tmp_path, monkeypatch, importing
):
    monkeypatch.setattr(forge, "PRIVATE", tmp_path)
    directory = tmp_path / "team"
    directory.mkdir()
    (directory / "hermes-profile-policy.json").write_text("{}")
    (directory / "forgejo-agent-access.json").write_text("{}")
    api = Mock(spec=Api)
    api.object.return_value = {
        "description": "Campo repository handoff seed",
        "full_name": "owner/legacy",
        "default_branch": "main",
        "private": True,
        "mirror": False,
        "fork": False,
    }
    assert forge.admission(api, "legacy", "seed", importing=importing).route == (
        "/api/v1/repos/owner/legacy"
    )
    api.object.assert_called_once_with("/api/v1/repos/owner/legacy")
    api.call.assert_not_called()


@pytest.mark.parametrize(
    ("field", "value"), [("visibility", "public"), ("description", "other")]
)
def test_existing_organization_must_match_team(field, value):
    api = Mock(spec=Api)
    api.object.return_value = {
        "visibility": "private",
        "description": "Campo sandbox managed repository access",
        field: value,
    }
    with pytest.raises(RuntimeError, match="not the Campo team organization"):
        team.organization(api)
    api.call.assert_not_called()


def test_ambiguous_team_admission_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(forge, "PRIVATE", tmp_path)
    directory = tmp_path / "team"
    directory.mkdir()
    (directory / "hermes-profile-policy.json").write_text("{}")
    (directory / "forgejo-agent-access.json").write_text(
        json.dumps(
            {
                "companies": {
                    "company": {
                        "project-a": {"repo": "first"},
                        "project-b": {"repo": "second"},
                    }
                }
            }
        )
    )
    api = Mock(spec=Api)
    with pytest.raises(RuntimeError, match="admits more than one repository"):
        forge.admission(api, "first", "seed", importing=True)
    api.object.assert_not_called()
    api.call.assert_not_called()


@pytest.mark.parametrize("state", ["ready", "terminated"])
def test_model_key_changes_only_after_managed_teammates_retire(
    guest, monkeypatch, state
):
    directory = install.PRIVATE / "team"
    directory.mkdir(parents=True)
    team.configure(
        directory, "company", "project", 53100, {"model": {"default": "local"}}
    )
    policy = directory / "hermes-profile-policy.json"
    model = {"name": "local", "port": 11434}
    (install.PRIVATE / "model.json").write_text(json.dumps(model))
    (install.PRIVATE / "model-key").write_text("old-fixture-key\n")
    (directory / "model.env").write_text("CAMPO_MODEL_API_KEY=old-fixture-key\n")
    previous = policy.read_bytes()

    api = Mock(spec=Api)
    api.call.return_value = [
        {"adapterConfig": {"managedProfile": True}, "lifecycleState": state},
        {"adapterConfig": {}, "lifecycleState": "ready"},
    ]
    monkeypatch.setattr(team, "paperclip_owner", lambda *_: api)
    monkeypatch.setattr(
        install, "team_profile_config", lambda model, key: {"model": model, "key": key}
    )

    if state == "ready":
        with pytest.raises(RuntimeError, match="Retire the managed teammates"):
            sandbox_guest.change_team_model(model, "new-fixture-key")
        assert policy.read_bytes() == previous
        assert (
            directory / "model.env"
        ).read_text() == "CAMPO_MODEL_API_KEY=old-fixture-key\n"
    else:
        assert sandbox_guest.change_team_model(model, "new-fixture-key") is True
        assert json.loads(policy.read_text())["profileConfig"] == {
            "model": model,
            "key": "new-fixture-key",
        }
        assert (
            directory / "model.env"
        ).read_text() == "CAMPO_MODEL_API_KEY=new-fixture-key\n"
    api.call.assert_called_once_with("/api/companies/company/agents")
