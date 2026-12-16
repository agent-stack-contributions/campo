"""Check split network settings, rule rendering, and legacy byte compatibility."""

import json
import subprocess
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from control_plane.sandbox import (
    guest_network,
    install,
    lifecycle,
    network_zones,
    settings,
)
from tests.test_sandbox_internet_access import BRIDGE, applied_rules, render, stage

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/network_zones"
SCHEMA = Draft202012Validator(
    json.loads((ROOT / "config/schemas/sandbox-network.schema.json").read_text())
)
ZONES = {"network_zones": {"research": {"roles": ["researcher"]}}}
RESEARCH = 'iifname "campo-research" oifname @uplinks'
DNS = "ct original ip daddr 192.168.5.3 ct original proto-dst 53 return"


def load(tmp_path, conf):
    path = tmp_path / "sandbox.yml"
    path.write_text(json.dumps(conf))
    return settings.load(path, default_revision=lambda: "a" * 40)


@pytest.mark.parametrize(
    "research",
    [
        {"roles": ["researcher"]},
        {"roles": [], "vault": "read-only", "git_host": False},
    ],
)
def test_settings_and_schema_accept_valid_research_settings(tmp_path, research):
    config = {"network_zones": {"research": research}, "internet_access": False}
    SCHEMA.validate(config)
    loaded = load(tmp_path, config)
    assert loaded["network_zones"] == {
        "research": {"vault": "none", "git_host": False} | research
    }
    assert settings.applied(loaded)["network_zones"] == loaded["network_zones"]


@pytest.mark.parametrize(
    ("config", "error"),
    [
        (ZONES | {"internet_access": True}, "cannot be combined"),
        ({"network_zones": None}, "Invalid network_zones mapping"),
        ({"network_zones": {"private": {}}}, "Invalid network_zones mapping"),
        ({"network_zones": {}}, r"Invalid network_zones\.research mapping"),
        (
            {"network_zones": {"research": {"roles": [], "extra": True}}},
            r"Invalid network_zones\.research mapping",
        ),
        ({"network_zones": {"research": {}}}, r"roles must be a list"),
        (
            {"network_zones": {"research": {"roles": "researcher"}}},
            r"roles must be a list",
        ),
        ({"network_zones": {"research": {"roles": [True]}}}, "lowercase slug"),
        (
            {"network_zones": {"research": {"roles": ["researcher\n"]}}},
            "lowercase slug",
        ),
        ({"network_zones": {"research": {"roles": ["a", "a"]}}}, "duplicates"),
        (
            {"network_zones": {"research": {"roles": [], "vault": "read-write"}}},
            "vault must be none or read-only",
        ),
        (
            {"network_zones": {"research": {"roles": [], "git_host": True}}},
            "git_host must be false",
        ),
        (
            {"network_zones": {"research": {"roles": [], "git_host": 0}}},
            "git_host must be false",
        ),
    ],
)
def test_invalid_settings_fail_in_yaml_and_schema(tmp_path, config, error):
    assert not SCHEMA.is_valid(config)
    with pytest.raises(ValueError, match=error):
        load(tmp_path, config)
    with pytest.raises(ValueError, match=error):
        settings.applied({"revision": "a" * 40} | config)


def test_only_an_explicit_matching_campo_role_selects_research(tmp_path):
    config = load(tmp_path, ZONES)
    matched = {"metadata": {"campoRole": "researcher", "campoIdentity": "not-the-role"}}
    assert network_zones.zone_for(config, matched) == "research"
    assert network_zones.zone_for({}, matched) == "private"
    for agent in (
        {},
        {"role": "researcher"},
        {"metadata": {"campoIdentity": "researcher"}},
        {"metadata": {"campoRole": "peer"}},
        {"metadata": {"campoRole": ["researcher"]}},
    ):
        assert network_zones.zone_for(config, agent) == "private"


def test_changing_zones_reconciles_shared_folders_even_without_workers(tmp_path):
    previous = load(tmp_path, {})
    split = load(tmp_path, ZONES)
    record = {"source": "/fixture/source"}
    assert lifecycle.update_operation(record, previous, split) == "vault"
    assert lifecycle.update_operation(record, split, previous) == "vault"
    with pytest.raises(RuntimeError, match="legacy VM"):
        lifecycle.update_operation({}, previous, split)


@pytest.mark.parametrize("policy", [install.SETUP, install.OFFLINE, install.INTERNET])
def test_unsplit_rules_match_main_byte_for_byte(guest, monkeypatch, policy):
    # Snapshots from main at 84b04de, with one model, a proxy and uplink ens3.
    stage(monkeypatch, guest)
    settings.atomic_json(
        install.PRIVATE / "model.json", {"name": "local", "port": 11434}
    )
    settings.atomic_json(install.PRIVATE / "packages.json", {"port": 18443})
    assert (
        render(monkeypatch, policy=policy).encode()
        == (FIXTURES / f"{policy}.nft").read_bytes()
    )


@pytest.mark.parametrize("policy", [install.OFFLINE, install.INTERNET])
def test_unsplit_rules_with_test_ports_and_hosted_tools(guest, monkeypatch, policy):
    stage(monkeypatch, guest)
    settings.atomic_json(
        install.PRIVATE / "model.json", {"name": "local", "port": 11434}
    )
    settings.atomic_json(install.PRIVATE / "packages.json", {"port": 18443})
    settings.atomic_json(
        install.PRIVATE / "hosted-tools.json",
        {"llm": {"address": ["192.168.5.2", 4000]}},
    )
    settings.atomic_json(install.PRIVATE / "test-ports.json", {"ports": [2222]})
    rules = render(monkeypatch, policy=policy)
    expected = (FIXTURES / f"{policy}.nft").read_text()
    assert "2222" in rules
    assert "ip daddr 192.168.5.2 tcp dport 4000 return" in rules
    assert "campo-research" not in rules
    # Removing the added test-port and hosted-tool lines reproduces the main snapshot.
    stripped = (
        "\n".join(
            line
            for line in rules.splitlines()
            if "2222" not in line and "tcp dport 4000 return" not in line
        )
        + "\n"
    )
    assert stripped == expected


def test_split_rule_order_and_scope(guest, monkeypatch):
    stage(monkeypatch, guest)
    settings.atomic_json(
        install.PRIVATE / "model.json", {"name": "local", "port": 11434}
    )
    settings.atomic_json(install.PRIVATE / "packages.json", {"port": 18443})
    settings.atomic_json(install.PRIVATE / "test-ports.json", {"ports": [2222]})
    rules = render(monkeypatch, policy=guest_network.SPLIT)
    guards, _, rest = rules.partition("chain output {")
    output, _, forward = rest.partition("chain forward {")
    assert DNS not in guards + output
    assert rules.count(DNS) == 1
    assert "192.168.0.0/16" in guards
    assert "fc00::/7" in guards
    assert "counter accept" not in output
    assert "2222" not in forward
    access = [
        f"{ingress} ip daddr 192.168.5.2 tcp dport {port} return"
        for ingress in (BRIDGE, RESEARCH)
        for port in (11434, 18443)
    ]
    assert [
        line.strip()
        for line in forward.splitlines()
        if line.startswith("        ") and not line.strip().startswith(("type", "#"))
    ] == [
        *access,
        "ct direction reply ct state established,related return",
        f"{RESEARCH} meta l4proto {{ tcp, udp }} {DNS}",
        f"{RESEARCH} jump private_destinations",
        f"{RESEARCH} counter accept",
        "oifname @uplinks counter reject",
    ]


def test_proxy_route_does_not_require_a_model(guest, monkeypatch):
    stage(monkeypatch, guest)
    settings.atomic_json(install.PRIVATE / "packages.json", {"port": 18443})
    rules = render(monkeypatch, policy=guest_network.SPLIT)
    assert f"{BRIDGE} ip daddr 192.168.5.2 tcp dport 18443 return" in rules


def test_applies_split_and_retries_failed_removal(guest, monkeypatch):
    stage(monkeypatch, guest)
    applied = applied_rules(monkeypatch)
    (install.PRIVATE / install.INTERNET_MARKER).touch()
    guest_network.configure_packages(ZONES)
    assert install.network_policy(install.PRIVATE) == guest_network.SPLIT
    assert not (install.PRIVATE / install.INTERNET_MARKER).exists()
    assert len(applied) == 1
    assert RESEARCH in applied[0]

    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, args)

    with monkeypatch.context() as failing:
        failing.setattr(install, "run", fail)
        with pytest.raises(subprocess.CalledProcessError):
            guest_network.configure_packages({})
    assert install.network_policy(install.PRIVATE) == guest_network.SPLIT
    guest_network.configure_packages({})
    assert install.network_policy(install.PRIVATE) == install.OFFLINE
    assert len(applied) == 2
    assert RESEARCH not in applied[-1]
    assert DNS not in applied[-1]
