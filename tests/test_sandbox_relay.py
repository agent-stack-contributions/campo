"""Check the scoped HAProxy halves that carry a research slot's traffic."""

from pathlib import Path
from typing import Any

from control_plane.sandbox import relay

PORT, DASHBOARD, REPORTS = 8645, 8646, 3100


def sample(directory: Path) -> relay.Relay:
    """One research slot's relay, on its own ports and directory."""
    return relay.Relay(
        uid=11002,
        port=PORT,
        dashboard=DASHBOARD,
        reports=REPORTS,
        directory=directory,
    )


def targets(config: str, directive: str) -> list[str]:
    """Every address a half listens on or forwards to."""
    found = []
    for line in config.splitlines():
        if not line.startswith(f"    {directive} "):
            continue
        parts = line.split()[1:]
        # A `server` line names its backend before the address it reaches.
        found.append(" ".join(parts[1:] if directive == "server" else parts))
    return found


def test_slot_half_reaches_only_its_own_ports_and_the_server_socket(tmp_path):
    config = relay.slot_config(sample(tmp_path))
    assert targets(config, "bind") == [
        f"unix@{relay.RELAY_DIR}/slot-11002-gateway.sock mode 600",
        f"unix@{relay.RELAY_DIR}/slot-11002-dashboard.sock mode 600",
        f"127.0.0.1:{REPORTS}",
    ]
    assert targets(config, "server") == [
        f"127.0.0.1:{PORT}",
        f"127.0.0.1:{DASHBOARD}",
        f"unix@{relay.RELAY_DIR}/slot-11002-reports.sock",
    ]


def test_server_half_answers_on_the_slot_ports_and_posts_reports(tmp_path):
    config = relay.server_config(sample(tmp_path))
    assert targets(config, "bind") == [
        f"127.0.0.1:{PORT}",
        f"127.0.0.1:{DASHBOARD}",
        f"unix@{relay.RELAY_DIR}/slot-11002-reports.sock mode 600",
    ]
    assert targets(config, "server") == [
        f"unix@{relay.RELAY_DIR}/slot-11002-gateway.sock",
        f"unix@{relay.RELAY_DIR}/slot-11002-dashboard.sock",
        f"127.0.0.1:{REPORTS}",
    ]


def test_no_half_routes_through_a_bridge_address(tmp_path):
    halves = (
        relay.slot_config(sample(tmp_path)),
        relay.server_config(sample(tmp_path)),
    )
    for config in halves:
        addresses = [
            target.split()[0]
            for directive in ("bind", "server")
            for target in targets(config, directive)
        ]
        assert addresses
        assert all(
            address.startswith(("127.0.0.1", "unix@")) for address in addresses
        ), addresses


def test_each_slot_owns_its_own_sockets(tmp_path):
    neighbour = relay.Relay(
        uid=11003,
        port=PORT,
        dashboard=DASHBOARD,
        reports=REPORTS,
        directory=tmp_path,
    )
    mine = relay.socket(sample(tmp_path), "reports")
    theirs = relay.socket(neighbour, "reports")
    assert mine != theirs
    assert "11003" not in mine


def test_attach_starts_each_half_after_the_namespace_it_borrows(tmp_path):
    services: dict[str, dict[str, Any]] = {}
    volumes: dict[str, dict[str, Any]] = {}
    relay.attach(services, volumes, sample(tmp_path))
    slot = services[relay.slot_service(11002)]
    server = services[relay.server_service(11002)]
    assert slot["network_mode"] == "service:slot-11002"
    assert server["network_mode"] == "service:server"
    assert slot["depends_on"] == {"slot-11002": {"condition": "service_started"}}
    assert server["depends_on"]["slot-11002-relay"] == {"condition": "service_started"}
    assert server["depends_on"]["server"] == {"condition": "service_healthy"}
    assert set(volumes) == {"slot-11002-relay-sockets"}
    assert slot["security_opt"] == server["security_opt"] == ["no-new-privileges:true"]


def test_the_halves_share_only_the_socket_directory_and_their_configs(tmp_path):
    services: dict[str, dict[str, Any]] = {}
    volumes: dict[str, dict[str, Any]] = {}
    relay.attach(services, volumes, sample(tmp_path))
    shared = f"slot-11002-relay-sockets:{relay.RELAY_DIR}"
    mounted = services["slot-11002-relay"]["volumes"]
    assert mounted[0] == shared
    assert services["slot-11002-relay-server"]["volumes"][0] == shared
    slot_cfg = tmp_path / "slot-11002-relay.cfg"
    server_cfg = tmp_path / "slot-11002-relay-server.cfg"
    assert slot_cfg.read_text() == relay.slot_config(sample(tmp_path))
    assert server_cfg.read_text() == relay.server_config(sample(tmp_path))
    assert [Path(source.split(":")[0]).name for source in mounted] == [
        "slot-11002-relay-sockets",
        "slot-11002-relay.cfg",
    ]
    assert mounted[-1].endswith(f":{relay.CONFIG}:ro")
