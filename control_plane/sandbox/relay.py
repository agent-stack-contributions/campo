"""Carry one research slot's traffic across the split network boundary.

A `zone: research` worker runs in its own network namespace with only the
`campo-research` bridge. It cannot reach Paperclip, and Paperclip cannot reach
the slot's gateway. Two HAProxy halves close that gap without putting the
worker on `campo-team`:

* the slot half shares the worker's namespace, listens on Paperclip's report
  port, and forwards those reports to the server half over a Unix socket;
* the server half shares Paperclip's namespace, listens on the slot's gateway
  and Dashboard ports, and forwards those to the slot half over Unix sockets.

Both halves share one socket directory volume and nothing else. Workers never
mount it, so a worker cannot reach another slot's sockets. Each half's routes
are fixed by its generated configuration: the slot half reaches only the
slot's own loopback ports, and the server half reaches only Paperclip's report
port.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

# split.nft opens public egress and DNS for this bridge only.
RESEARCH_BRIDGE = "campo-research"
# split.nft removes 127.0.0.53 from the guest output chain, so the resolver of
# this guest is the only one a research container may ask.
RESEARCH_DNS = "192.168.5.3"
# The relay image pinned in components/agent-runtime/hermes/hire.
HAPROXY_IMAGE = (
    "haproxy@sha256:7430e63d3052198b18a40665b59a5826bc428e8bceb0c561d82258149ef855ee"
)
# Both halves mount the shared socket directory here, and nowhere else.
RELAY_DIR = "/run/campo-relay"
CONFIG = "/usr/local/etc/haproxy/haproxy.cfg"
LOOPBACK = "127.0.0.1"
# What a worker container reports to when it shares Paperclip's network.
DEFAULT_REPORTS = 3100

# Relay limits for one research slot's Paperclip traffic (dispatch, Dashboard,
# and status reports are short REST/health calls, not bulk transfers):
# - maxconn 256 caps one slot's concurrent sockets so a runaway worker cannot
#   exhaust file descriptors on the shared Paperclip side.
# - timeout connect 3s fails fast on a dead loopback/Unix-socket peer.
# - timeout client/server 120s covers slow Paperclip dispatch handshakes and
#   Dashboard queries; any report, dispatch, or stream idle past 120s is
#   silently closed by HAProxy and fails the in-flight request.
# Before changing these values, verify live dispatch, Dashboard, and report
# round-trips across both relay halves (including any slow dispatch call).
GLOBAL = """global
    maxconn 256

defaults
    mode tcp
    timeout connect 3s
    timeout client 120s
    timeout server 120s
"""


def slot_service(uid: int) -> str:
    """The Compose service that shares the worker's namespace."""
    return f"slot-{uid}-relay"


def server_service(uid: int) -> str:
    """The Compose service that shares Paperclip's namespace."""
    return f"{slot_service(uid)}-server"


@dataclass(frozen=True)
class Relay:
    """The ports and directory of one research slot's relay."""

    uid: int
    port: int
    dashboard: int
    reports: int
    directory: Path


def socket(relay: Relay, name: str) -> str:
    """The path of one socket, the only thing both halves share."""
    return f"unix@{RELAY_DIR}/slot-{relay.uid}-{name}.sock"


def slot_config(relay: Relay) -> str:
    """The half that shares the worker's namespace."""
    return (
        GLOBAL
        + f"""
# The worker's own namespace: the slot's gateway and Dashboard listen on the
# slot's ports here, and the slot's reports leave here for the server half.
frontend slot_gateway
    bind {socket(relay, "gateway")} mode 600
    default_backend gateway

frontend slot_dashboard
    bind {socket(relay, "dashboard")} mode 600
    default_backend dashboard

frontend slot_reports
    bind {LOOPBACK}:{relay.reports}
    default_backend reports

backend gateway
    server slot {LOOPBACK}:{relay.port}

backend dashboard
    server slot {LOOPBACK}:{relay.dashboard}

backend reports
    server server {socket(relay, "reports")}
"""
    )


def server_config(relay: Relay) -> str:
    """The half that shares Paperclip's namespace."""
    return (
        GLOBAL
        + f"""
# Paperclip's namespace: dispatch and the Dashboard arrive here on the slot's
# ports, and the only route out reaches Paperclip's report port.
frontend slot_gateway
    bind {LOOPBACK}:{relay.port}
    default_backend gateway

frontend slot_dashboard
    bind {LOOPBACK}:{relay.dashboard}
    default_backend dashboard

frontend slot_reports
    bind {socket(relay, "reports")} mode 600
    default_backend reports

backend gateway
    server slot {socket(relay, "gateway")}

backend dashboard
    server slot {socket(relay, "dashboard")}

backend reports
    server paperclip {LOOPBACK}:{relay.reports}
"""
    )


def write(relay: Relay) -> tuple[Path, Path]:
    """Write both configurations into the team directory and return them."""
    slot = relay.directory / f"{slot_service(relay.uid)}.cfg"
    server = relay.directory / f"{server_service(relay.uid)}.cfg"
    for path, content in ((slot, slot_config(relay)), (server, server_config(relay))):
        path.write_text(content)
        path.chmod(0o644)
    return slot, server


def attach(
    services: dict[str, Any], volumes: dict[str, dict[str, Any]], relay: Relay
) -> None:
    """Add both relay halves for one research slot to a Compose overlay."""
    slots = f"slot-{relay.uid}"
    socket_volume = f"{slots}-relay-sockets"
    volumes[socket_volume] = {}
    shared = f"{socket_volume}:{RELAY_DIR}"
    slot_cfg, server_cfg = write(relay)
    # The slot half joins the worker's namespace, which is where the research
    # placement came from: sharing it is what keeps the worker off Paperclip's
    # bridge while its ports stay reachable.
    services[slot_service(relay.uid)] = {
        "image": HAPROXY_IMAGE,
        "command": ["haproxy", "-f", CONFIG],
        "network_mode": f"service:{slots}",
        "restart": "unless-stopped",
        "security_opt": ["no-new-privileges:true"],
        "depends_on": {slots: {"condition": "service_started"}},
        "volumes": [shared, f"{slot_cfg}:{CONFIG}:ro"],
    }
    services[server_service(relay.uid)] = {
        "image": HAPROXY_IMAGE,
        "command": ["haproxy", "-f", CONFIG],
        "network_mode": "service:server",
        "restart": "unless-stopped",
        "security_opt": ["no-new-privileges:true"],
        "depends_on": {
            "server": {"condition": "service_healthy"},
            slot_service(relay.uid): {"condition": "service_started"},
        },
        "volumes": [shared, f"{server_cfg}:{CONFIG}:ro"],
    }
