"""Check the host-enforced test VM network and scoped SSH ingress."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from control_plane.sandbox import testenv, testenv_network
from control_plane.sandbox.cli import GUEST, Sandbox

ROOT = Path(__file__).resolve().parents[1]


def test_nic_has_only_explicit_endpoints():
    nic = testenv.network(27643, 18443).split(",")
    assert set(nic) == {
        "user",
        "model=virtio-net-pci",
        "restrict=on",
        "ipv6=off",
        "net=192.168.5.0/24",
        "host=192.168.5.254",
        "hostfwd=tcp:127.0.0.1:27643-192.168.5.15:22",
        "guestfwd=tcp:192.168.5.2:18443-cmd:/usr/bin/nc -w 15 127.0.0.1 18443",
    }
    assert "guestfwd=" not in testenv.network(27643, None)


def test_routes_use_the_shared_guest_state_even_after_an_upgrade():
    sandbox = Mock(spec=Sandbox)
    sandbox.source.return_value = f"{GUEST}/releases/new/source"
    testenv.route(sandbox, [27643])
    assert f"PYTHONPATH={GUEST}/releases/new/source" in sandbox.guest.call_args.args
    assert f"CAMPO_GUEST_HOME={GUEST}" in sandbox.guest.call_args.args
    assert sandbox.guest.call_args.kwargs == {"data": b"[27643]"}


def test_firewall_only_admits_test_port_from_team():
    original = (ROOT / "control_plane/sandbox/offline.nft").read_text()
    applied = testenv_network.allow_tests(original, [27643], "campo-team")
    assert (
        'iifname "campo-team" oifname @uplinks ip daddr 192.168.5.2 tcp dport { 27643 } return'
        in applied
    )
    assert (
        applied.count(
            "oifname @uplinks ip daddr 192.168.5.2 tcp dport { 27643 } return"
        )
        == 2
    )
    assert applied.count("oifname @uplinks counter reject") == 2
    assert testenv_network.allow_tests(original, [], "campo-team") == original


@pytest.mark.parametrize(
    "value", [[1], [True], [27643, 27643], ["27643"], {"port": 27643}]
)
def test_firewall_rejects_bad_port_lists(value):
    with pytest.raises(ValueError, match="ports"):
        testenv_network.test_ports(value)


def test_seed_contains_public_participants_without_default_user(tmp_path):
    host = tmp_path / "host"
    host.write_text("test host key")
    host.with_suffix(".pub").write_text("ssh-ed25519 host-key")
    cloud = testenv.seed_config(["ssh-ed25519 project-key"], host, None)
    assert cloud["users"] == [
        {
            "name": "tester",
            "shell": "/bin/bash",
            "groups": ["docker"],
            "lock_passwd": True,
            "ssh_authorized_keys": ["ssh-ed25519 project-key"],
        }
    ]
    assert cloud["ssh_pwauth"] is False
    assert "AllowUsers tester" in cloud["write_files"][0]["content"]


def test_key_options_and_private_files_are_rejected(tmp_path):
    path = tmp_path / "id.pub"
    path.write_text('command="bad" ssh-ed25519 AAAAA comment')
    with pytest.raises(ValueError, match="OpenSSH public key"):
        testenv.public_key(path)
    path.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
    with pytest.raises(ValueError, match="OpenSSH public key"):
        testenv.public_key(path)
    path.write_text("ssh-ed25519 ABCEabc12== optional comment")
    assert testenv.public_key(path) == "ssh-ed25519 ABCEabc12=="
