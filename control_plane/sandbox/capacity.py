"""Start isolated Hermes workers in the sandbox's existing Compose project."""

import getpass
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from control_plane.sandbox import (
    experiments,
    install_time,
    packages,
    relay,
    settings,
    team,
    vault,
)

UNIT = "campo-hermes-capacity"


def enable(root: Path, private: Path, state: Path) -> None:
    from control_plane.sandbox.install import run

    socket = f"""[Socket]
ListenStream={private / "team" / team.CAPACITY_SOCKET}
Accept=yes
SocketMode=0600
SocketUser={getpass.getuser()}

[Install]
WantedBy=sockets.target
"""
    service = f"""[Service]
User={getpass.getuser()}
WorkingDirectory={root}
ExecStart=/usr/bin/python3 -m control_plane.sandbox.capacity {private} {state}
StandardInput=socket
StandardOutput=socket
StandardError=journal
UMask=0077
NoNewPrivileges=true
# Pass the configured timeout to socket-activated capacity.deploy() runs;
# removing this silently falls back to the default wait on slow hosts.
Environment={install_time.ENV}={install_time.current().total}
"""
    changed = False
    for name, content in ((f"{UNIT}.socket", socket), (f"{UNIT}@.service", service)):
        path = Path("/etc/systemd/system") / name
        if not path.is_file() or path.read_text() != content:
            run("sudo", "tee", str(path), data=content, capture=True)
            changed = True
    if changed:
        run("sudo", "systemctl", "daemon-reload")
    run("sudo", "systemctl", "enable", "--now", f"{UNIT}.socket")


def next_slot(registered: list[team.Slot], server_port: int | None) -> team.Slot:
    used = {
        port for _, gateway, dashboard in registered for port in (gateway, dashboard)
    }
    if server_port is not None:
        used.add(server_port)
    ports = (port for port in range(team.GATEWAY_PORT, 65536) if port not in used)
    gateway, dashboard = next(ports, None), next(ports, None)
    if gateway is None or dashboard is None:
        raise RuntimeError(
            "The sandbox has run out of Hermes gateway and Dashboard ports."
        )
    uid = max((slot[0] for slot in registered), default=team.FIRST_UID - 1) + 1
    return uid, gateway, dashboard


def forget_relay(command: list[str], paperclip: Path, names: list[str]) -> None:
    """Remove relay halves the saved stack still defines for a private slot."""
    subprocess.run(  # noqa: S603 -- only the sandbox operator's fixed Compose files
        [*command, "rm", "--stop", "--force", *names],
        cwd=paperclip,
        check=False,
        stdout=sys.stderr,
        stderr=sys.stderr,
        timeout=install_time.OVERHEAD,
    )


def compose_command(paperclip: Path) -> list[str]:
    # Compose reads JSON overlays as YAML. Use the same files and project as Ansible.
    return [
        "docker",
        "compose",
        "--project-name",
        "campo-sandbox-paperclip",
        "--project-directory",
        str(paperclip),
        "-f",
        "upstream/docker/docker-compose.yml",
        "-f",
        "compose.yaml",
        "-f",
        "site.compose.yaml",
    ]


def deploy(  # noqa: PLR0913 -- the slot plus the placement it deploys
    private: Path,
    state: Path,
    source: Path,
    slot: team.Slot,
    *,
    zone: str = team.ZONE_PRIVATE,
    research_vault: str = "none",
) -> None:
    from control_plane.sandbox.install import read_inventory

    overlay = private / "paperclip.compose.json"
    values = json.loads(overlay.read_text())
    base = source / "components/agent-runtime/hermes/hire/profile.compose.yml"
    # Apply saves this guest's single localhost inventory. Use it when hiring
    # so the worker gets the same shared folders that Ansible mounted for the lead.
    inventory = read_inventory(private / "inventory.json")
    team.register_services(
        values,
        base,
        private / "team",
        slot,
        mounts=vault.worker_paths(state, inventory),
        zone=zone,
        research_vault=research_vault,
    )
    if zone == team.ZONE_RESEARCH:
        # A placement can follow an apply that never rendered a research slot,
        # so make sure the bridge the worker joins exists in this stack.
        values.setdefault("networks", {})[relay.RESEARCH_BRIDGE] = (
            team.research_network()
        )
    paperclip = state / "paperclip"
    compose = paperclip / "site.compose.yaml"
    previous = compose.read_text()
    uid = slot[0]
    worker = f"slot-{uid}"
    # A research slot starts its two relay halves with the worker, so the slot
    # never runs with half of its only route to Paperclip.
    names = [worker, f"{worker}-dashboard"]
    if zone == team.ZONE_RESEARCH:
        names += [relay.slot_service(uid), relay.server_service(uid)]
    command = compose_command(paperclip)
    waits = install_time.current()
    # The saved stack is only replaced below, so a relay the new private
    # placement drops is still defined here and can be removed with its own
    # containers instead of being orphaned by the write. Each half is dropped on
    # its own: an interrupted apply can leave just one defined, and a lone half
    # outlives the slot whose namespace it borrows.
    stale = [
        name
        for name in (relay.slot_service(uid), relay.server_service(uid))
        if f'"{name}"' in previous
    ]
    if zone != team.ZONE_RESEARCH and stale:
        forget_relay(command, paperclip, stale)
    try:
        settings.atomic_json(compose, values)
        packages.update_overlay(compose, [worker], private)
        subprocess.run(  # noqa: S603 -- only the sandbox operator's fixed Compose files
            [
                *command,
                "run",
                "--rm",
                "--no-deps",
                "--pull",
                "never",
                f"{worker}-store",
            ],
            cwd=paperclip,
            check=True,
            stdout=sys.stderr,
            # Initializing the named volume on disk/CPU contention can exceed 20s;
            # keep this inside Waits.capacity's 2 * OVERHEAD allowance.
            timeout=install_time.OVERHEAD * 2,
        )
        subprocess.run(  # noqa: S603 -- start precisely the new worker and Dashboard
            [
                *command,
                "up",
                "--wait",
                "--wait-timeout",
                str(waits.dashboard),
                "--no-deps",
                "--no-build",
                "--pull",
                "never",
                *names,
            ],
            cwd=paperclip,
            check=True,
            stdout=sys.stderr,
            timeout=waits.dashboard + install_time.OVERHEAD,
        )
        settings.atomic_json(overlay, json.loads(compose.read_text()))
        experiments.ensure_worker_users(private)
    except (OSError, ValueError, subprocess.SubprocessError):
        temporary = compose.with_suffix(".restore")
        temporary.write_text(previous)
        temporary.replace(compose)
        raise


def grow(private: Path, state: Path, source: Path, requested: int) -> None:
    with team.deployment_lock(private):
        registered = team.slots(private)
        if requested <= len(registered):
            return
        if requested != len(registered) + 1:
            raise ValueError("Hermes capacity requests add one worker at a time.")
        directory = private / "team"
        policy = json.loads((directory / team.POLICY).read_text())
        slot = next_slot(registered, urlsplit(policy["paperclipApiUrl"]).port)
        deploy(private, state, source, slot)
        settings.atomic_json(
            directory / team.REGISTRY,
            [*team.entries(directory, team.REGISTRY), team.slot_entry(slot)],
        )


if __name__ == "__main__":
    os.umask(0o077)
    private_arg, state_arg = map(Path, sys.argv[1:])
    try:
        grow(private_arg, state_arg, Path.cwd(), int(sys.stdin.readline(24)))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Could not add Hermes capacity: {error}", file=sys.stderr)
        print("unavailable")
    else:
        print("ready")
