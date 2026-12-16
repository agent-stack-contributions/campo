"""Verify split networking allows approved hosted tools on private bridges only."""

from pathlib import Path

import pytest

from control_plane.sandbox import (
    compute,
    guest_network,
    network_zones,
    packages,
    tool_delivery,
)

NFT_TEMPLATE = (
    "table inet campo {\n"
    "  chain output {\n"
    "    hook output priority -5; policy accept;\n"
    "  }\n"
    "  chain forward {\n"
    "    hook forward priority -5; policy accept;\n"
    "  }\n"
    "}\n"
)


def test_split_network_allows_hosted_tools_for_private_bridges_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(packages, "saved", lambda _p: {"port": 18080})
    monkeypatch.setattr(
        guest_network, "model_ports", lambda _p, _pkg: {("192.168.5.2", 18818)}
    )
    monkeypatch.setattr(tool_delivery, "addresses", lambda _p: {("192.168.5.2", 19100)})
    rules = guest_network.add_service_routes(
        NFT_TEMPLATE, tmp_path, guest_network.SPLIT
    )
    # Model and package routes are allowed from both private and research bridges.
    assert (
        'iifname { "campo-model", "campo-team" } oifname @uplinks '
        "ip daddr 192.168.5.2 tcp dport 18818 return"
    ) in rules
    assert (
        'iifname "campo-research" oifname @uplinks '
        "ip daddr 192.168.5.2 tcp dport 18818 return"
    ) in rules
    # Hosted project tool route is allowed from private bridges...
    assert (
        'iifname { "campo-model", "campo-team" } oifname @uplinks '
        "ip daddr 192.168.5.2 tcp dport 19100 return"
    ) in rules
    # ...and NEVER from the public research bridge.
    assert (
        'iifname "campo-research" oifname @uplinks '
        "ip daddr 192.168.5.2 tcp dport 19100 return"
    ) not in rules


def test_offline_network_still_allows_hosted_tools_for_private_bridges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(packages, "saved", lambda _p: {})
    monkeypatch.setattr(
        guest_network, "model_ports", lambda _p, _pkg: {("192.168.5.2", 18818)}
    )
    monkeypatch.setattr(tool_delivery, "addresses", lambda _p: {("192.168.5.2", 19100)})
    rules = guest_network.add_service_routes(
        NFT_TEMPLATE, tmp_path, guest_network.OFFLINE
    )
    assert (
        'iifname { "campo-model", "campo-team" } oifname @uplinks '
        "ip daddr 192.168.5.2 tcp dport 19100 return"
    ) in rules
    assert "campo-research" not in rules


def test_incompatible_internet_access_errors_name_network_zones():
    with pytest.raises(ValueError, match=r"network_zones\.research\.roles"):
        network_zones.parse(
            {
                "internet_access": True,
                "network_zones": {"research": {"roles": ["researcher"]}},
            }
        )
    with pytest.raises(ValueError, match="network_zones"):
        compute.parse(
            {"internet_access": True, "compute": {"queue": True}},
            cpus=2,
            managed=True,
        )
