"""Check shared worker mounts and keep the default Compose bytes stable."""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from jinja2 import Environment

from control_plane.sandbox import (
    doctor_mounts,
    relay,
    settings,
    team,
    vault,
    zone_placement,
)

ROOT = Path(__file__).resolve().parents[1]
BASE = Path("/campo/components/agent-runtime/hermes/hire/profile.compose.yml")
FIXTURES = Path(__file__).parent / "fixtures/network_zones"
FOLDERS = [
    ("vault", Path("/vault")),
    ("inputs", Path("/inputs")),
    ("outputs", Path("/outputs")),
]


def slot_compose(tmp_path, *, mounts=None, **extra):
    directory = tmp_path / "team"
    (directory / "secrets").mkdir(parents=True)
    overlay: dict[str, Any] = {"services": {}, "volumes": {}}
    team.register_services(
        overlay,
        BASE,
        directory,
        (11002, 8645, 8646),
        mounts=FOLDERS if mounts is None else mounts,
        **extra,
    )
    return settings.document(overlay).replace(str(tmp_path), "/private").encode()


def lead_compose(**extra):
    path = (
        ROOT / "components/agent-runtime/hermes/deploy/templates/hermes.compose.yml.j2"
    )
    env = Environment(trim_blocks=True)  # noqa: S701 -- trusted YAML, not HTML
    env.filters.update(to_json=json.dumps, hash=lambda *_: "config-digest")
    return (
        env.from_string(path.read_text())
        .render(
            component={"value": {"roles": [{"profile": "campo-agent", "port": 8642}]}},
            component_root="/stack/hermes",
            component_hermes_image="hermes:local",
            component_hermes_configurations={"campo-agent": {}},
            stack_root="/stack",
            stack_shared_vault=True,
            stack_files_inputs="/inputs",
            stack_files_outputs="/outputs",
            **extra,
        )
        .encode()
        + b"\n"
    )


def test_legacy_compose_matches_main_byte_for_byte(tmp_path):
    # Captured from main 2032ce2e39d6 before zone-based mount selection.
    assert (
        slot_compose(tmp_path) == (FIXTURES / "legacy-slot.json.snapshot").read_bytes()
    )
    lead_baseline = json.loads((FIXTURES / "legacy-lead.yml.snapshot").read_text())
    assert lead_compose() == lead_baseline.encode()


STAGING = "/stack/staging"
STAGING_TARGET = "/opt/files/staging"
SPLIT = {"network_zones": {"research": {"roles": ["researcher"]}}}


@pytest.mark.parametrize(
    ("zone", "policy", "shared", "roots"),
    [
        ("research", "none", [], "/opt/data:/opt/files/staging"),
        (
            "research",
            "read-only",
            ["/vault:/opt/knowledge:ro"],
            "/opt/data:/opt/files/staging",
        ),
        (
            "private",
            "none",
            [
                "/vault:/opt/knowledge",
                "/inputs:/opt/files/inputs:ro",
                "/outputs:/opt/files/outputs",
            ],
            "/opt/data:/opt/knowledge:/opt/files/outputs",
        ),
    ],
)
def test_slot_mounts_match_its_zone(tmp_path, zone, policy, shared, roots):
    folders = [*FOLDERS, ("staging", Path(STAGING))]
    services = json.loads(
        slot_compose(tmp_path, mounts=folders, zone=zone, research_vault=policy)
    )["services"]
    worker = services["slot-11002"]
    assert worker["volumes"][-1] == {
        "type": "bind",
        "source": STAGING,
        "target": STAGING_TARGET,
        "read_only": zone == "private",
        "bind": {"create_host_path": False},
    }
    assert [
        bind
        for bind in worker["volumes"]
        if isinstance(bind, str)
        and bind.startswith(("/vault:", "/inputs:", "/outputs:"))
    ] == shared
    assert worker["environment"]["CAMPO_STAGING"] == STAGING_TARGET
    assert worker["environment"]["HERMES_WRITE_SAFE_ROOT"] == roots
    if zone == "research":
        assert worker["labels"][vault.ZONE_LABEL] == zone
        assert not {"CAMPO_INPUTS", "CAMPO_OUTPUTS"} & worker["environment"].keys()
        assert ("CAMPO_VAULT" in worker["environment"]) == (policy == "read-only")
    assert STAGING_TARGET not in json.dumps(services["slot-11002-dashboard"])


def test_research_slot_joins_only_the_research_bridge_with_the_guest_dns(tmp_path):
    # split.nft closes the guest's loopback stub, so the only resolver a
    # research container may ask is the one on the uplink.
    rendered = json.loads(slot_compose(tmp_path, mounts=FOLDERS, zone="research"))
    worker = rendered["services"]["slot-11002"]
    assert worker["networks"] == ["campo-research"]
    assert worker["dns"] == ["192.168.5.3"]
    assert "campo-team" not in json.dumps(worker)
    # The relay shares the worker's namespace, but the worker never mounts it.
    assert relay.slot_service(11002) in rendered["services"]
    assert relay.server_service(11002) in rendered["services"]
    assert relay.RELAY_DIR not in json.dumps(worker)


def test_a_slot_that_leaves_research_drops_both_relay_halves(tmp_path):
    directory = tmp_path / "team"
    (directory / "secrets").mkdir(parents=True)
    overlay: dict[str, Any] = {"services": {}, "volumes": {}}
    slot = (11002, 8645, 8646)
    halves = (relay.slot_service(11002), relay.server_service(11002))
    team.register_services(
        overlay, BASE, directory, slot, mounts=FOLDERS, zone="research"
    )
    assert all(half in overlay["services"] for half in halves)
    # The halves borrow the slot's and Paperclip's namespaces, so a slot that
    # moves back to the private bridge must not leave one running behind.
    team.register_services(
        overlay, BASE, directory, slot, mounts=FOLDERS, zone="private"
    )
    assert not [half for half in halves if half in overlay["services"]]
    worker = overlay["services"]["slot-11002"]
    assert worker["network_mode"] == "service:server"
    assert "dns" not in worker


def test_private_slot_keeps_paperclips_bridge_without_a_dns_override(tmp_path):
    worker = json.loads(slot_compose(tmp_path, mounts=FOLDERS, zone="private"))[
        "services"
    ]["slot-11002"]
    assert worker["network_mode"] == "service:server"
    assert "dns" not in worker
    assert "networks" not in worker


def test_rebinding_research_removes_old_private_mounts_and_settings(tmp_path):
    folders = [*FOLDERS, ("staging", Path(STAGING))]
    overlay = tmp_path / "compose.json"
    worker = {
        "volumes": ["profile:/opt/data"],
        "environment": {},
        "labels": {vault.ZONE_LABEL: "research"},
    }
    vault.bind_worker(worker, folders, "slot-11002", zone="private")
    settings.atomic_json(overlay, {"services": {"slot-11002": worker}})
    vault.update_workers(overlay, ["slot-11002"], folders)
    worker = json.loads(overlay.read_text())["services"]["slot-11002"]
    assert worker["volumes"][0] == "profile:/opt/data"
    assert [bind["target"] for bind in worker["volumes"][1:]] == [STAGING_TARGET]
    assert worker["environment"] == {
        "CAMPO_STAGING": STAGING_TARGET,
        "HERMES_WRITE_SAFE_ROOT": "/opt/data:/opt/files/staging",
    }


def test_staging_is_guest_local_and_lead_mounts_it_read_only():
    inventory = {"stack_root": "/stack"}
    vault.set_requested_inventory(inventory, SPLIT)
    assert vault.worker_paths(Path("/stack"), inventory)[-1] == (
        "staging",
        Path(STAGING),
    )
    assert not vault.declared(SPLIT)
    lead = yaml.safe_load(
        lead_compose(stack_files_staging=inventory["stack_files_staging"])
    )["services"]["campo-agent"]
    stage = lead["volumes"][-1]
    assert stage["source"] == STAGING
    assert stage["target"] == STAGING_TARGET
    assert stage["read_only"]
    assert lead["environment"]["CAMPO_STAGING"] == STAGING_TARGET
    assert STAGING_TARGET not in lead["environment"]["HERMES_WRITE_SAFE_ROOT"]
    vault.set_requested_inventory(inventory, {})
    assert "stack_files_staging" not in inventory


def test_doctor_checks_each_slot_as_its_own_uid(tmp_path, monkeypatch):
    settings.atomic_json(
        tmp_path / "paperclip.compose.json",
        {
            "services": {
                "slot-11002": {
                    "labels": {vault.ZONE_LABEL: "research"},
                    "networks": ["campo-research"],
                    "dns": ["192.168.5.3"],
                },
                "slot-11003": {"network_mode": "service:server"},
            }
        },
    )
    monkeypatch.setattr(
        team, "slots", lambda _: [(11002, 8645, 8646), (11003, 8647, 8648)]
    )
    monkeypatch.setattr(
        doctor_mounts,
        "read_inventory",
        lambda _: {
            "stack_components": {"hermes": {"roles": [{"profile": "campo-agent"}]}}
        },
    )
    monkeypatch.setattr(
        doctor_mounts, "container", lambda project, service: f"{project}/{service}"
    )
    commands = []

    def run(*args):
        commands.append(args)
        if args[0] == "inspect":
            # `docker inspect` prints the mode as a JSON string, so it arrives
            # quoted exactly like this.
            if "slot-11002" in args[-1]:
                return '"default" {"campo-research":{}} ["192.168.5.3"]'
            return '"container:abc" {} null'
        return "/opt/files/inputs is present" if args[2] == "11002" else ""

    monkeypatch.setattr(doctor_mounts, "docker", run)
    # Each slot answers for its mounts and for the bridge it is placed on.
    results_ = doctor_mounts.results(tmp_path)
    assert [result.ok for result in results_] == [
        True,
        False,
        True,
        True,
        True,
    ]
    assert [result.service for result in results_] == [
        "worker mounts",
        "worker mounts",
        "worker zone",
        "worker mounts",
        "worker zone",
    ]
    probes = [args for args in commands if args[0] == "exec"]
    assert [args[:4] for args in probes] == [
        ("exec", "--user", "hermes", "hermes/campo-agent"),
        ("exec", "--user", "11002", "paperclip/slot-11002"),
        ("exec", "--user", "11003", "paperclip/slot-11003"),
    ]
    assert probes[1][-3:] == ("research", "/opt/files/inputs", "/opt/files/outputs")
    assert probes[2][-2:] == ("private", STAGING_TARGET)


def test_doctor_probe_checks_linux_paths_and_mount_flags(tmp_path):
    if not Path("/proc/self/mountinfo").is_file():
        pytest.skip("Linux mount table required")
    missing = tmp_path / "missing"
    dangling = tmp_path / "dangling"
    dangling.symlink_to(missing)

    def probe(*args):
        return subprocess.check_output(  # noqa: S603 -- local interpreter and fixed probe
            [sys.executable, "-I", "-c", doctor_mounts.PROBE, *args], text=True
        ).strip()

    assert not probe("research", str(missing))
    assert "is present" in probe("research", str(dangling))
    assert "is not mounted read-only" in probe("private", str(tmp_path))
    if os.statvfs("/sys").f_flag & os.ST_RDONLY and Path("/sys").is_mount():
        assert not probe("private", "/sys")


@pytest.mark.parametrize(
    ("zone", "inspect", "ok"),
    [
        # The quoted container mode of a private slot is a pass, not a failure.
        ("private", '"container:abc" {} null', True),
        ("private", '"default" {} null', False),
        ("private", '"container:abc" {"campo-research":{}} null', False),
        ("research", '"default" {"campo-research":{}} ["192.168.5.3"]', True),
        ("research", '"default" {"campo-research":{},"campo-team":{}} null', False),
        ("research", '"default" {"campo-research":{}} null', False),
        ("research", '"default" {"campo-team":{}} ["192.168.5.3"]', False),
        # Anything the host cannot parse is reported, never read as attached.
        ("private", "not json at all", False),
        ("research", "not json at all", False),
    ],
)
def test_live_failures_read_the_quoted_network_mode(monkeypatch, zone, inspect, ok):
    monkeypatch.setattr(doctor_mounts, "docker", lambda *args: inspect)
    monkeypatch.setattr(
        doctor_mounts, "container", lambda project, service: f"{project}/{service}"
    )
    failures = doctor_mounts.live_failures("paperclip", "slot-11002", zone)
    assert (not failures) is ok, failures


@pytest.mark.parametrize(
    ("saved", "expected"),
    [
        (
            {"network_zones": {"research": {"roles": ["r"], "vault": "read-only"}}},
            "read-only",
        ),
        ({}, "none"),
    ],
)
def test_compose_reads_the_saved_vault_without_the_caller_passing_it(
    tmp_path, monkeypatch, saved, expected
):
    # A research slot is rendered again on every apply, and the saved policy is
    # what that apply deploys, so the render must not depend on a caller
    # remembering to hand the vault over.
    private = tmp_path / "private"
    private.mkdir()
    (private / "paperclip.env").write_text("")
    if saved:
        zone_placement.save_policy(private / "team", saved)
    seen: dict[str, Any] = {}
    monkeypatch.setattr(team, "slots", lambda _: [(11002, 8645, 8646)])
    monkeypatch.setattr(team, "register_services", lambda *_, **kw: seen.update(kw))

    team.compose(
        ROOT,
        private,
        "image",
        tmp_path / "bridge",
        zones={11002: team.ZONE_RESEARCH},
    )

    assert seen["zone"] == team.ZONE_RESEARCH
    assert seen["research_vault"] == expected
