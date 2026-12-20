"""Exercise the sandbox's native team configuration without starting services."""

import hashlib
import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from control_plane.sandbox import capacity, forge, install, relay, team, vault
from control_plane.sandbox import guest as sandbox_guest
from control_plane.sandbox.services import Api, ApiError

source = Path(__file__).resolve().parents[1]


def test_team_starts_empty_and_keeps_registered_workers_isolated(tmp_path):
    bridge = tmp_path / "paperclip" / "task-helper"
    env = tmp_path / "paperclip.env"
    env.write_text("UNCHANGED=fixture\n")
    empty = team.compose(source, tmp_path, "fixture/hermes:local", bridge)
    assert list(empty["services"]) == ["server"]
    registered = [(11001, 18642, 18643), (11002, 18644, 18645)]
    registry = tmp_path / "team" / team.REGISTRY
    registry.write_text(json.dumps([team.slot_entry(slot) for slot in registered]))
    (tmp_path / "zulip-trust.pem").write_text("Fixture trust roots\n")
    knowledge = tmp_path / "knowledge" / "vault"
    overlay = team.compose(
        source, tmp_path, "fixture/hermes:local", bridge, mounts=[("vault", knowledge)]
    )
    assert (
        team.compose(
            source,
            tmp_path,
            "fixture/hermes:local",
            bridge,
            mounts=[("vault", knowledge)],
        )
        == overlay
    )
    assert env.read_text().count("HERMES_PROFILE_IMAGE=") == 1
    assert f"PAPERCLIP_TASK_BRIDGE_DIR={bridge}" in env.read_text().splitlines()
    overlay["services"]["server"].update(
        image="fixture/paperclip:local", healthcheck={"test": ["CMD", "true"]}
    )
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
        assert worker["depends_on"]["server"]["condition"] == "service_healthy"
        assert (
            worker["depends_on"][slot + "-store"]["condition"]
            == "service_completed_successfully"
        )
        assert dashboard["depends_on"][slot]["condition"] == "service_healthy"
        assert worker["healthcheck"]["test"][0] == "CMD"
        assert "/run/secrets/hermes-admin" not in worker_mounts
        assert "/etc/paperclip" not in worker_mounts
        assert worker["environment"]["CAMPO_VAULT"] == "/opt/knowledge"
        assert worker_mounts["/opt/knowledge"] == str(knowledge)
        assert "/opt/knowledge" not in dashboard_mounts
        assert "/opt/knowledge" not in {
            mount["target"] for mount in services[slot + "-store"]["volumes"]
        }
        assert worker["environment"]["SSL_CERT_FILE"] == "/run/zulip-trust.pem"
        assert worker["environment"]["REQUESTS_CA_BUNDLE"] == "/run/zulip-trust.pem"
        assert worker_mounts["/run/zulip-trust.pem"] == str(
            tmp_path / "zulip-trust.pem"
        )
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


@pytest.mark.parametrize("external", [False, True])
def test_capacity_deploy_mounts_the_vault_from_saved_inventory(
    tmp_path, monkeypatch, external
):
    private = tmp_path / "private"
    (private / "team" / "secrets").mkdir(parents=True)
    state = tmp_path / "stack"
    paperclip = state / "paperclip"
    paperclip.mkdir(parents=True)
    (paperclip / "site.compose.yaml").write_text("{}\n")
    overlay = private / "paperclip.compose.json"
    overlay.write_text('{"services": {}, "volumes": {}}\n')
    variables: dict[str, object] = {"stack_shared_vault": True}
    if external:
        variables["stack_shared_vault_mount"] = str(vault.EXTERNAL_MOUNT)
    install.save_inventory(variables, private / "inventory.json")
    mount_check = Mock()
    monkeypatch.setattr(vault, "require_mount", mount_check)
    monkeypatch.setattr(subprocess, "run", Mock())

    capacity.deploy(private, state, source, (11001, 18642, 18643))

    services = json.loads(overlay.read_text())["services"]
    expected = vault.EXTERNAL_MOUNT if external else state / "knowledge/vault"
    assert f"{expected}:/opt/knowledge" in services["slot-11001"]["volumes"]
    assert services["slot-11001"]["environment"]["CAMPO_VAULT"] == "/opt/knowledge"
    assert all(
        "/opt/knowledge" not in entry
        for entry in services["slot-11001-dashboard"]["volumes"]
    )
    assert mount_check.call_count == int(external)


def test_capacity_forgets_only_the_retired_slot_and_keeps_its_profile_volume(
    tmp_path, monkeypatch
):
    private = tmp_path / "private"
    directory = private / "team"
    (directory / "secrets").mkdir(parents=True)
    state = tmp_path / "stack"
    paperclip = state / "paperclip"
    paperclip.mkdir(parents=True)
    policy_slot = (11001, 18642, 18643)
    retired_slot = (11002, 18644, 18645)
    live_slot = (11003, 18646, 18647)
    (directory / team.POLICY).write_text(
        json.dumps(
            {
                "slots": [team.slot_entry(policy_slot)],
                "paperclipApiUrl": "http://127.0.0.1:18640",
            }
        )
    )
    (directory / team.REGISTRY).write_text(
        json.dumps([team.slot_entry(retired_slot), team.slot_entry(live_slot)])
    )
    capacity.note_retiring(private, retired_slot, "worker")
    services = {
        name: {"image": "fixture"}
        for slot in (policy_slot, retired_slot, live_slot)
        for name in (
            f"slot-{slot[0]}",
            f"slot-{slot[0]}-dashboard",
            f"slot-{slot[0]}-store",
        )
    }
    services.update(
        {
            relay.slot_service(retired_slot[0]): {},
            relay.server_service(retired_slot[0]): {},
            relay.slot_service(live_slot[0]): {},
        }
    )
    overlay = private / "paperclip.compose.json"
    overlay.write_text(
        json.dumps(
            {
                "services": dict(services),
                "volumes": {
                    f"slot-{retired_slot[0]}-store": {},
                    f"slot-{retired_slot[0]}-relay-sockets": {},
                    f"slot-{live_slot[0]}-store": {},
                },
            }
        )
    )
    site = paperclip / "site.compose.yaml"
    site.write_text(
        json.dumps(
            {
                "services": dict(services),
                "volumes": {
                    f"slot-{retired_slot[0]}-store": {},
                    f"slot-{retired_slot[0]}-relay-sockets": {},
                    f"slot-{live_slot[0]}-store": {},
                },
            }
        )
    )
    (directory / "hermes-slot-zones.json").write_text(
        json.dumps({"11002": "private", "11003": "research"})
    )
    runs: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: runs.append(args[0]))

    assert capacity.forget_slot(private, state, retired_slot[0]) == "removed"
    removed_names = {
        f"slot-{retired_slot[0]}",
        f"slot-{retired_slot[0]}-dashboard",
        f"slot-{retired_slot[0]}-store",
        relay.slot_service(retired_slot[0]),
        relay.server_service(retired_slot[0]),
    }
    command = runs[0]
    assert command[:6] == [
        "docker",
        "compose",
        "--project-name",
        "campo-sandbox-paperclip",
        "--project-directory",
        str(paperclip),
    ]
    assert command[6:8] == ["-f", "upstream/docker/docker-compose.yml"]
    assert command[8:10] == ["-f", "compose.yaml"]
    assert command[10:12] == ["-f", "site.compose.yaml"]
    assert command[12:15] == ["rm", "--stop", "--force"]
    assert set(command[15:]) == removed_names
    assert set(team.slots(private)) == {policy_slot, live_slot}
    assert team.workers(private) == [
        f"slot-{policy_slot[0]}",
        f"slot-{live_slot[0]}",
    ]
    for path in (overlay, site):
        saved = json.loads(path.read_text())
        # The archived profile volume is kept; only the retired slot's socket
        # volume and its exact service entries go.
        assert f"slot-{retired_slot[0]}-store" in saved["volumes"]
        assert f"slot-{retired_slot[0]}-relay-sockets" not in saved["volumes"]
        assert f"slot-{live_slot[0]}-store" in saved["volumes"]
        assert removed_names.isdisjoint(saved["services"])
        assert f"slot-{live_slot[0]}" in saved["services"]
        assert f"slot-{policy_slot[0]}-dashboard" in saved["services"]
    assert json.loads((directory / "hermes-slot-zones.json").read_text()) == {
        "11003": "research"
    }
    policy = json.loads((directory / team.POLICY).read_text())
    assert [
        int(Path(row["adminTokenFile"]).name.removeprefix("dashboard-"))
        for row in policy["slots"]
    ] == [policy_slot[0]]
    assert [
        row["adminTokenFile"] for row in team.entries(directory, team.REGISTRY)
    ] == [team.slot_entry(live_slot)["adminTokenFile"]]
    # A repeated call finds nothing left to remove and does not touch another slot.
    assert capacity.forget_slot(private, state, retired_slot[0]) == "removed"
    assert len([item for item in runs if item[:2] == ["docker", "compose"]]) == 1


def test_capacity_refreshes_the_hire_policy_after_forgetting_a_slot(
    tmp_path, monkeypatch
):
    private = tmp_path / "private"
    directory = private / "team"
    directory.mkdir(parents=True)
    slot = (11001, 18642, 18643)
    (directory / team.POLICY).write_text(
        json.dumps(
            {
                "companyId": "company",
                "slots": [team.slot_entry(slot)],
                "staffing": {"models": {"fixture": "route"}},
            }
        )
    )
    (directory / team.REGISTRY).write_text(json.dumps([team.slot_entry(slot)]))
    capacity.note_retiring(private, slot, "identity")
    monkeypatch.setattr(subprocess, "run", Mock())
    assert capacity.forget_slot(private, tmp_path, slot[0]) == "removed"
    policy = json.loads((directory / team.POLICY).read_text())
    assert policy["slots"] == []
    assert policy["companyId"] == "company"
    assert policy["staffing"] == {"models": {"fixture": "route"}}
    assert team.slots(private) == []


def test_capacity_removes_the_relays_of_a_slot_leaving_research(tmp_path, monkeypatch):
    private = tmp_path / "private"
    (private / "team" / "secrets").mkdir(parents=True)
    state = tmp_path / "stack"
    paperclip = state / "paperclip"
    paperclip.mkdir(parents=True)
    site = paperclip / "site.compose.yaml"
    halves = [relay.slot_service(11001), relay.server_service(11001)]
    site.write_text(json.dumps({"services": dict.fromkeys(halves)}))
    overlay = private / "paperclip.compose.json"
    overlay.write_text('{"services": {}, "volumes": {}}\n')
    install.save_inventory({}, private / "inventory.json")
    runs: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: runs.append(args[0]))

    capacity.deploy(private, state, source, (11001, 18642, 18643))

    # A relay the saved stack still defines would keep borrowing namespaces of
    # a slot that is back on the private bridge, so it goes before the write.
    saved = json.loads(site.read_text())["services"]
    assert not [half for half in halves if half in saved]
    removed = [run for run in runs if "rm" in run]
    assert removed
    assert removed[0][-2:] == halves


def test_capacity_removes_a_lone_relay_half_an_apply_left_behind(tmp_path, monkeypatch):
    private = tmp_path / "private"
    (private / "team" / "secrets").mkdir(parents=True)
    state = tmp_path / "stack"
    paperclip = state / "paperclip"
    paperclip.mkdir(parents=True)
    site = paperclip / "site.compose.yaml"
    half = relay.slot_service(11001)
    site.write_text(json.dumps({"services": {half: {}}}))
    (private / "paperclip.compose.json").write_text('{"services": {}, "volumes": {}}\n')
    install.save_inventory({}, private / "inventory.json")
    runs: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: runs.append(args[0]))

    capacity.deploy(private, state, source, (11001, 18642, 18643))

    # One half is enough to orphan; it is still removed before the write.
    assert half not in json.loads(site.read_text())["services"]
    removed = [run for run in runs if "rm" in run]
    assert removed
    assert removed[0][-1:] == [half]


def test_slot_dashboard_health_allows_a_slow_start(tmp_path, monkeypatch):
    private = tmp_path / "private"
    (private / "team" / "secrets").mkdir(parents=True)
    state = tmp_path / "stack"
    (state / "paperclip").mkdir(parents=True)
    (state / "paperclip" / "site.compose.yaml").write_text("{}\n")
    overlay = private / "paperclip.compose.json"
    overlay.write_text('{"services": {}, "volumes": {}}\n')
    install.save_inventory({}, private / "inventory.json")
    monkeypatch.setattr(subprocess, "run", Mock())

    capacity.deploy(private, state, source, (11001, 18642, 18643))

    services = json.loads(overlay.read_text())["services"]
    health = services["slot-11001-dashboard"]["healthcheck"]
    # Compose --wait fails on the first unhealthy report, so start_interval keeps
    # startup checks fast inside start_period while relaxing steady-state probes.
    assert health["test"][:3] == ["CMD", "bash", "-c"]
    assert health["start_period"] == "300s"
    assert health["start_interval"] == "2s"
    assert int(health["interval"].removesuffix("s")) >= 30
    assert health["retries"] == 3


def test_slot_dashboard_configures_non_loopback_public_url(tmp_path, monkeypatch):
    private = tmp_path / "private"
    (private / "team" / "secrets").mkdir(parents=True)
    state = tmp_path / "stack"
    (state / "paperclip").mkdir(parents=True)
    (state / "paperclip" / "site.compose.yaml").write_text("{}\n")
    overlay = private / "paperclip.compose.json"
    overlay.write_text('{"services": {}, "volumes": {}}\n')
    install.save_inventory({}, private / "inventory.json")
    monkeypatch.setattr(subprocess, "run", Mock())

    capacity.deploy(private, state, source, (11001, 18642, 18643))

    environment = json.loads(overlay.read_text())["services"]["slot-11001-dashboard"][
        "environment"
    ]
    # Slot Dashboards share a loopback. A non-loopback public URL turns on the
    # login gate, so the page never carries the admin token.
    assert environment["HERMES_DASHBOARD_PUBLIC_URL"].startswith("https://")
    assert "127.0.0.1" not in environment["HERMES_DASHBOARD_PUBLIC_URL"]
    assert "localhost" not in environment["HERMES_DASHBOARD_PUBLIC_URL"]


def test_team_renders_fresh_dashboard_token_pairs_after_removal(tmp_path):
    bridge = tmp_path / "paperclip" / "task-helper"
    (tmp_path / "paperclip.env").write_text("")
    directory = tmp_path / "team"
    directory.mkdir()
    pooled = (11001, 18642, 18643)
    registered = (11002, 18644, 18645)
    (directory / team.POLICY).write_text(
        json.dumps({"slots": [team.slot_entry(pooled)]})
    )
    (directory / team.REGISTRY).write_text(json.dumps([team.slot_entry(registered)]))
    team.compose(source, tmp_path, "fixture/hermes:local", bridge)
    keys = [
        directory / "secrets" / f"dashboard-{slot[0]}" for slot in (pooled, registered)
    ]

    # Keep raw credentials out of assertion introspection and --showlocals.
    def fingerprint(path: Path) -> bytes:
        return hashlib.sha256(path.read_bytes()).digest()

    previous = {
        fingerprint(path)
        for key in keys
        for path in (key, key.with_suffix(".dashboard"))
    }
    for key in keys:
        key.unlink()
        key.with_suffix(".dashboard").unlink()

    team.compose(source, tmp_path, "fixture/hermes:local", bridge)

    rotated = [fingerprint(key) for key in keys]
    assert all(value not in previous for value in rotated)
    assert len(set(rotated)) == len(keys)
    assert all(
        fingerprint(key.with_suffix(".dashboard")) == fingerprint(key) for key in keys
    )
    assert all((key.stat().st_mode & 0o777) == 0o600 for key in keys)
    assert all(
        (key.with_suffix(".dashboard").stat().st_mode & 0o777) == 0o444 for key in keys
    )
    assert team.slots(tmp_path) == [pooled, registered]

    team.compose(source, tmp_path, "fixture/hermes:local", bridge)

    preserved = all(
        fingerprint(key) == fingerprint(key.with_suffix(".dashboard")) == value
        for key, value in zip(keys, rotated, strict=True)
    )
    assert preserved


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


def test_default_model_key_changes_in_the_policy_for_future_hires(guest, monkeypatch):
    from tests.test_sandbox_model_endpoint import hermes_guest

    hermes_guest(guest, monkeypatch, fresh=False)
    directory = install.PRIVATE / "team"
    directory.mkdir(parents=True)
    team.configure(
        directory, "company", "project", 53100, {"model": {"default": "local"}}
    )
    model = {"name": "local", "port": 11434}
    (install.PRIVATE / "model.json").write_text(json.dumps(model))
    (install.PRIVATE / "model-key").write_text("old-fixture-key\n")
    (directory / "model.env").write_text("CAMPO_MODEL_API_KEY=old-fixture-key\n")
    assert sandbox_guest.change_team_model(model, "new-fixture-key")
    policy = json.loads((directory / team.POLICY).read_text())
    assert policy["profileConfig"]["model"]["default"] == "local"
    assert policy["profileConfig"]["model"]["key_env"] == "CAMPO_MODEL_API_KEY"
    assert "new-fixture-key" not in json.dumps(policy)
    assert (
        directory / "model.env"
    ).read_text() == "CAMPO_MODEL_API_KEY=new-fixture-key\n"
