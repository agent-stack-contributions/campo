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

from control_plane.sandbox import doctor_mounts, settings, team, vault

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
    path = ROOT / "deploy/roles/component/templates/hermes.compose.yml.j2"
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
                "slot-11002": {"labels": {vault.ZONE_LABEL: "research"}},
                "slot-11003": {},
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
        return "/opt/files/inputs is present" if args[2] == "11002" else ""

    monkeypatch.setattr(doctor_mounts, "docker", run)
    assert [result.ok for result in doctor_mounts.results(tmp_path)] == [
        True,
        False,
        True,
    ]
    assert [args[:4] for args in commands] == [
        ("exec", "--user", "hermes", "hermes/campo-agent"),
        ("exec", "--user", "11002", "paperclip/slot-11002"),
        ("exec", "--user", "11003", "paperclip/slot-11003"),
    ]
    assert commands[1][-3:] == ("research", "/opt/files/inputs", "/opt/files/outputs")
    assert commands[2][-2:] == ("private", STAGING_TARGET)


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
