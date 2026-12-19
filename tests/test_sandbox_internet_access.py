"""Check the opt-in sandbox internet access setting and its guest firewall policy."""

import json
import re
from pathlib import Path

import pytest

from control_plane.sandbox import (
    cli,
    doctor_checks,
    install,
    lifecycle,
    packages,
    settings,
)

REPO = Path(__file__).resolve().parents[1]
POLICY_DIR = REPO / "control_plane/sandbox"
BRIDGE = 'iifname { "campo-model", "campo-team" } oifname @uplinks'


def stage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point install.ROOT at a copy of the real rule files, like a live guest."""
    root = tmp_path / "source"
    (root / "control_plane/sandbox").mkdir(parents=True)
    for name in install.POLICY_FILES.values():
        (root / "control_plane/sandbox" / name).write_bytes(
            (POLICY_DIR / name).read_bytes()
        )
    monkeypatch.setattr(install, "ROOT", root)
    monkeypatch.setattr(install, "PRIVATE", tmp_path / "private")
    install.PRIVATE.mkdir()
    return root


def render(monkeypatch: pytest.MonkeyPatch, *, policy: str = install.SETUP) -> str:
    applied: list[str] = []

    def run(*args: str, capture: bool = False, data: str | None = None) -> str:
        if args[:3] == ("ip", "-4", "-json"):
            return '[{"dev": "ens3"}]'
        if args[:3] == ("ip", "-6", "-json"):
            return "[]"
        if args == ("sudo", "nft", "-f", "-"):
            applied.append(data or "")
        return ""

    monkeypatch.setattr(install, "run", run)
    install.guarded_network(policy=policy, install_tools=False)
    assert len(applied) == 1
    return applied[0]


def injected(name: str) -> str:
    body = (
        (POLICY_DIR / name)
        .read_text()
        .replace(
            "table inet campo_sandbox {",
            'table inet campo_sandbox {\n    set uplinks { type ifname; elements = {"ens3"}; }',
        )
    )
    return "destroy table inet campo_sandbox\n" + body


def applied_rules(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the rule body install writes when it rewrites the firewall."""
    applied: list[str] = []

    def run(*args: str, capture: bool = False, data: str | None = None) -> str:
        if args[:3] == ("ip", "-4", "-json"):
            return '[{"dev": "ens3"}]'
        if args[:3] == ("ip", "-6", "-json"):
            return "[]"
        if args == ("sudo", "nft", "-f", "-"):
            applied.append(data or "")
        return ""

    monkeypatch.setattr(install, "run", run)
    return applied


def test_default_setting_renders_todays_rules_byte_for_byte(guest, monkeypatch):
    stage(monkeypatch, guest)
    assert render(monkeypatch, policy=install.SETUP) == injected("isolation.nft")
    assert render(monkeypatch, policy=install.OFFLINE) == injected("offline.nft")


def test_setup_and_offline_write_no_opt_in_marker(guest, monkeypatch):
    stage(monkeypatch, guest)
    render(monkeypatch, policy=install.SETUP)
    assert not (install.PRIVATE / install.INTERNET_MARKER).exists()
    render(monkeypatch, policy=install.OFFLINE)
    assert (install.PRIVATE / install.OFFLINE_MARKER).exists()
    assert not (install.PRIVATE / install.INTERNET_MARKER).exists()


def test_rewriting_the_firewall_fails_closed_without_an_opt_in(guest, monkeypatch):
    stage(monkeypatch, guest)
    # A shared repository is configured, but the sandbox never opted in, so the
    # saved policy is still the open setup policy.
    (install.PRIVATE / "packages.json").write_text("{}\n")
    assert install.network_policy(install.PRIVATE) == install.SETUP

    applied = applied_rules(monkeypatch)
    install.rewrite_firewall(install.PRIVATE)

    # The rewrite closes the guest instead of applying the open setup policy.
    assert len(applied) == 1
    assert applied[0] == injected("offline.nft")
    assert applied[0] != injected("isolation.nft")


def test_rewriting_the_firewall_leaves_an_opted_in_guest_open(guest, monkeypatch):
    stage(monkeypatch, guest)
    (install.PRIVATE / install.INTERNET_MARKER).touch()
    assert install.network_policy(install.PRIVATE) == install.INTERNET

    applied = applied_rules(monkeypatch)
    install.rewrite_firewall(install.PRIVATE)

    assert len(applied) == 1
    assert applied[0] == render(monkeypatch, policy=install.INTERNET)


def test_internet_access_reaches_only_the_agent_containers(guest, monkeypatch):
    stage(monkeypatch, guest)
    (install.PRIVATE / "model.json").write_text('{"name": "local", "port": 11434}')
    rules = render(monkeypatch, policy=install.INTERNET)
    _, rest = rules.split("chain output {", maxsplit=1)
    output, forward = rest.split("chain forward {", maxsplit=1)

    # The agent bridges reach public addresses, but private ones still stop.
    assert f"{BRIDGE} jump private_destinations" in forward
    assert f"{BRIDGE} counter accept" in forward
    assert f"{BRIDGE} counter reject" not in forward
    # The model route still returns before the agent rules.
    assert f"{BRIDGE} ip daddr 192.168.5.2 tcp dport 11434 return" in forward
    # Every other bridge, and the guest itself, stay closed.
    assert "oifname @uplinks counter reject" in forward
    assert "oifname @uplinks counter reject" in output
    assert "counter accept" not in output
    # The only way out of the guest is the resolver the containers need.
    assert (
        output.count("ct original ip daddr 192.168.5.3 ct original proto-dst 53 return")
        == 1
    )


def test_internet_access_keeps_private_lan_and_metadata_addresses_blocked(
    guest, monkeypatch
):
    stage(monkeypatch, guest)
    rules = render(monkeypatch, policy=install.INTERNET)
    private = rules.split("chain output {", maxsplit=1)[0]
    assert "private_destinations" in private
    for blocked in ("10.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16"):
        assert blocked in private
    assert "fc00::/7" in private
    assert "fe80::/10" in private


def test_the_opt_in_marker_records_the_policy_and_outranks_the_offline_marker(
    guest, monkeypatch
):
    stage(monkeypatch, guest)
    assert install.network_policy(install.PRIVATE) == install.SETUP
    (install.PRIVATE / install.OFFLINE_MARKER).touch()
    assert install.network_policy(install.PRIVATE) == install.OFFLINE
    render(monkeypatch, policy=install.INTERNET)
    assert (install.PRIVATE / install.INTERNET_MARKER).exists()
    assert install.network_policy(install.PRIVATE) == install.INTERNET
    render(monkeypatch, policy=install.OFFLINE)
    assert install.network_policy(install.PRIVATE) == install.OFFLINE


def test_no_hard_coded_offline_network_policy_outside_the_policy_function():
    offenders = []
    for path in sorted((REPO / "control_plane/sandbox").glob("*.py")):
        for number, line in enumerate(path.read_text().splitlines(), start=1):
            if (
                re.search(r"guarded_network\(\s*offline", line)
                or "offline=offline()" in line
            ):
                offenders.append(f"{path.name}:{number}")
    assert offenders == []


def test_the_setting_must_be_a_strict_boolean(tmp_path):
    file = tmp_path / "sandbox.yml"
    values: list[object] = ["yes", "true", 1, []]
    for value in values:
        file.write_text(f"internet_access: {json.dumps(value)}\n")
        with pytest.raises(ValueError, match="internet_access must be true or false"):
            settings.load(file, default_revision=lambda: "a" * 40)


def test_absent_setting_leaves_the_record_unchanged(tmp_path):
    file = tmp_path / "sandbox.yml"
    file.write_text("vm: {}\n")
    config = settings.load(file, default_revision=lambda: "a" * 40)
    assert "internet_access" not in config
    assert "internet_access" not in settings.applied(config | {"revision": "a" * 40})


def test_the_setting_round_trips_through_the_saved_record(tmp_path):
    file = tmp_path / "sandbox.yml"
    file.write_text("internet_access: true\n")
    config = settings.load(file, default_revision=lambda: "a" * 40)
    assert config["internet_access"] is True
    assert settings.applied(config)["internet_access"] is True


def test_removing_the_key_fails_closed(tmp_path):
    previous = {"revision": "a" * 40, "model": None, "internet_access": True}
    desired = {"revision": "a" * 40, "model": None}
    record = {"source": "/fixture/source"}

    # A sandbox with workers reconciles the firewall when only the setting changes.
    assert lifecycle.update_operation(record, previous, desired) == "packages"
    assert lifecycle.update_operation(record, desired, previous) == "packages"


def test_a_legacy_vm_refuses_the_setting(tmp_path):
    previous = {"revision": "a" * 40, "model": None}
    desired = previous | {"internet_access": True}
    with pytest.raises(RuntimeError, match="legacy VM"):
        lifecycle.update_operation({}, previous, desired)


def test_the_drop_list_removes_a_setting_left_out_of_the_yaml(guest, monkeypatch):
    previous = {
        "revision": "a" * 40,
        "model": None,
        "internet_access": True,
        "source": "/fixture/source",
    }
    desired = {"revision": "a" * 40, "model": None}

    install.PRIVATE.mkdir()
    lab = object.__new__(cli.Sandbox)
    lab.name = "campo-work"
    lab.pending = Path("/nonexistent")
    lab.state = install.PRIVATE / "work.json"
    lab.state.write_text("{}\n")
    monkeypatch.setattr(cli.Sandbox, "read", lambda self: previous)
    monkeypatch.setattr(settings, "applied", lambda state: state)
    monkeypatch.setattr(lifecycle, "require_same_layout", lambda *args: None)
    mode, target = lifecycle.operation(lab, desired)
    assert mode == "packages"
    assert "internet_access" not in target


def test_safety_defaults_apply_whenever_a_registry_is_reachable(tmp_path):
    age = packages.DEFAULT_SAFETY_AGE_DAYS
    overlay = tmp_path / "compose.json"
    overlay.write_text(
        json.dumps({"services": {"worker": {"environment": {"HOME": "/opt/data"}}}})
    )

    # Internet access without a shared repository: defaults only, no proxy settings.
    assert packages.update_overlay(overlay, ["worker"], tmp_path, safety_age=age)
    environment = json.loads(overlay.read_text())["services"]["worker"]["environment"]
    assert environment["UV_EXCLUDE_NEWER"] == f"P{age}D"
    assert environment["npm_config_ignore_scripts"] == "true"
    assert environment["pnpm_config_minimum_release_age"] == str(age * 1440)
    assert "UV_DEFAULT_INDEX" not in environment
    assert "npm_config_registry" not in environment

    # Neither: the overlay goes back to what it was.
    assert packages.update_overlay(overlay, ["worker"], tmp_path)
    assert json.loads(overlay.read_text()) == {
        "services": {"worker": {"environment": {"HOME": "/opt/data"}, "volumes": []}}
    }


def test_a_shared_repository_stays_the_only_index(tmp_path):
    config = settings.package_settings(
        {"port": 18443, "ca_file": "root-ca.pem"}, tmp_path
    )
    assert config is not None
    environment = packages.client_environment(config)
    assert environment["UV_DEFAULT_INDEX"] == environment["PIP_INDEX_URL"]
    assert "pypi.org" not in environment["UV_DEFAULT_INDEX"]
    assert "registry.npmjs.org" not in environment["npm_config_registry"]


def test_host_install_inventories_refuse_the_setting():
    tasks = (REPO / "deploy/roles/preflight/tasks/main.yml").read_text()
    assert "internet_access | default(false) | bool" in tasks
    assert "only applies to a Campo sandbox" in tasks


def test_doctor_reports_firewall_drift_and_agreement(guest, monkeypatch):
    stage(monkeypatch, guest)
    rendered = render(monkeypatch, policy=install.INTERNET)
    live = {"value": rendered}

    monkeypatch.setattr(install, "run", lambda *args, **kwargs: live["value"])
    ok = doctor_checks.network_results(install.PRIVATE)
    assert ok[0].ok is True
    assert "internet access on" in ok[0].detail

    live["value"] = "table inet campo_sandbox {\n}\n"
    drift = doctor_checks.network_results(install.PRIVATE)
    assert drift[0].ok is False
    assert "differ from the saved policy" in drift[0].detail
    assert "sandbox apply" in drift[0].fix


def test_doctor_matches_canonicalized_live_nft_output(guest, monkeypatch):
    """Real `nft list table` prints packet/byte counters, filter-offset priorities,
    and explicit icmp/icmpv6 reject reasons."""
    stage(monkeypatch, guest)
    render(monkeypatch, policy=install.INTERNET)
    canonical = """table inet campo_sandbox {
        chain private_destinations {
            meta l4proto { tcp, udp } ct original ip daddr 192.168.5.3 ct original proto-dst 53 return
            ip daddr { 10.0.0.0/8, 100.64.0.0/10, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16 } counter packets 3 bytes 180 reject with icmp port-unreachable
            ip6 daddr { fc00::/7, fe80::/10 } counter packets 0 bytes 0 reject with icmpv6 port-unreachable
        }
        chain output {
            type filter hook output priority filter - 5; policy accept;
            ct direction reply ct state established,related return
            meta l4proto { tcp, udp } ct original ip daddr 192.168.5.3 ct original proto-dst 53 return
            oifname @uplinks counter packets 6 bytes 651 reject
        }
        chain forward {
            type filter hook forward priority filter - 5; policy accept;
            ct direction reply ct state established,related return
            oifname @uplinks counter packets 0 bytes 0 reject
        }
    }"""
    monkeypatch.setattr(install, "run", lambda *args, **kwargs: canonical)
    ok = doctor_checks.network_results(install.PRIVATE)
    assert ok[0].ok is True
    assert "live rules match the saved policy" in ok[0].detail


def test_status_reports_the_setting(guest, monkeypatch, capsys):
    stage(monkeypatch, guest)
    lab = object.__new__(cli.Sandbox)
    lab.name = "campo-work"
    lab.state = install.PRIVATE / "work.json"
    lab.pending = install.PRIVATE / "work.pending.json"
    settings.atomic_json(lab.state, {"revision": "a" * 40, "internet_access": True})
    monkeypatch.setattr(cli.Sandbox, "instance_status", lambda self: "Stopped")
    monkeypatch.setattr(
        cli.Sandbox, "read", lambda self: json.loads(self.state.read_text())
    )
    lab.status()
    assert "Internet access: on" in capsys.readouterr().out


@pytest.mark.parametrize("policy", ["offline", "internet", "split", "setup"])
def test_apt_timers_disabled_under_post_setup_policies(guest, monkeypatch, policy):
    from control_plane.sandbox import guest_network

    stage(monkeypatch, guest)
    calls: list[tuple[str, ...]] = []

    def run(*args: str, capture: bool = False, data: str | None = None) -> str:
        calls.append(args)
        if args[:3] == ("ip", "-4", "-json"):
            return '[{"dev": "ens3"}]'
        if args[:3] == ("ip", "-6", "-json"):
            return "[]"
        if args[:4] == ("sudo", "systemctl", "list-unit-files", "--no-legend"):
            return (
                "apt-daily.timer enabled enabled\n"
                "apt-daily-upgrade.service static -\n"
                "unattended-upgrades.service enabled enabled\n"
            )
        return ""

    monkeypatch.setattr(install, "run", run)
    install.guarded_network(policy=policy, install_tools=False)
    systemctl_calls = [
        call
        for call in calls
        if call[:2] == ("sudo", "systemctl") and "nftables.service" not in call
    ]
    if policy == install.SETUP:
        assert not systemctl_calls
    else:
        assert systemctl_calls == [
            (
                "sudo",
                "systemctl",
                "list-unit-files",
                "--no-legend",
                "--no-pager",
                *guest_network.OFFLINE_APT_STOP_UNITS,
            ),
            (
                "sudo",
                "systemctl",
                "disable",
                "apt-daily.timer",
                "unattended-upgrades.service",
            ),
            (
                "sudo",
                "systemctl",
                "stop",
                "--no-block",
                "apt-daily.timer",
                "unattended-upgrades.service",
                "apt-daily-upgrade.service",
            ),
        ]
