"""Start isolated Hermes workers in the sandbox's existing Compose project."""

import getpass
import json
import os
import subprocess
import sys
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from control_plane.sandbox import (
    experiments,
    install_time,
    packages,
    relay,
    settings,
    team,
    teardown,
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
    from control_plane.sandbox import dashboard_lease

    sweep, timer = dashboard_lease.sweep_units(root, private, state)
    changed = False
    for name, content in (
        (f"{UNIT}.socket", socket),
        (f"{UNIT}@.service", service),
        (f"{UNIT}-sweep.service", sweep),
        (f"{UNIT}-sweep.timer", timer),
    ):
        path = Path("/etc/systemd/system") / name
        if not path.is_file() or path.read_text() != content:
            run("sudo", "tee", str(path), data=content, capture=True)
            changed = True
    if changed:
        run("sudo", "systemctl", "daemon-reload")
    run("sudo", "systemctl", "enable", "--now", f"{UNIT}.socket", f"{UNIT}-sweep.timer")


def next_slot(
    registered: list[team.Slot],
    server_port: int | None,
    *,
    retired: Iterable[int] = (),
) -> team.Slot:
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
    reserved = [slot[0] for slot in registered] + list(retired)
    uid = max(reserved, default=team.FIRST_UID - 1) + 1
    return uid, gateway, dashboard


def forget_relay(command: list[str], paperclip: Path, names: list[str]) -> None:
    """Remove relay halves the saved stack still defines for a private slot."""
    subprocess.run(  # noqa: S603 -- only the sandbox operator's fixed Compose files
        [*command, "rm", "--stop", "--force", *names],
        cwd=paperclip,
        check=False,
        stdout=sys.stderr,
        stderr=sys.stderr,
        timeout=install_time.remaining(install_time.OVERHEAD),
    )


def compose_command(paperclip: Path) -> list[str]:
    """The native Compose command for the sandbox's saved stack."""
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


def slot_service_names(uid: int) -> list[str]:
    """Every Compose service one worker slot can own."""
    w = f"slot-{uid}"
    return [
        w,
        f"{w}-dashboard",
        f"{w}-store",
        relay.slot_service(uid),
        relay.server_service(uid),
    ]


def slot_uid(row: dict[str, object]) -> int | None:
    """The user ID a saved runtime or hire-policy slot entry reserves."""
    name = Path(str(row.get("adminTokenFile", ""))).name
    suffix = name.removeprefix("dashboard-")
    return int(suffix) if suffix.isdecimal() else None


def defined_services(text: str, names: list[str]) -> list[str]:
    """The names a saved Compose document still defines, in stable order."""
    if not text.strip():
        return []
    services = json.loads(text).get("services") or {}
    return [name for name in names if name in services]


# Retired slot ledger; kept after teardown so a UID is never reassigned.
RETIRED = "hermes-retired-slots.json"
VOLUME_PROJECT = "campo-sandbox-paperclip"


def retired_slots(private: Path) -> list[dict[str, object]]:
    """The retirement teardown ledger, oldest entry first."""
    path = private / "team" / RETIRED
    if not path.is_file():
        return []
    return list(json.loads(path.read_text()))


def retired_uids(private: Path) -> list[int]:
    """Every slot user ID a retirement has reserved for good."""
    return [int(str(item["uid"])) for item in retired_slots(private)]


def retired_slot(private: Path, identity: str) -> int | None:
    """The slot user ID a retired staffing identity recorded, if any."""
    rows = retired_slots(private)
    return next(
        (int(str(i["uid"])) for i in rows if i.get("identity") == identity), None
    )


def note_retiring(
    private: Path, slot: team.Slot, identity: str, *, profile: str | None = None
) -> bool:
    """Record a slot before termination; return False if already present."""
    rows = retired_slots(private)
    if any(int(str(item["uid"])) == slot[0] for item in rows):
        return False
    rows.append(
        {
            "uid": slot[0],
            "identity": identity,
            "profile": profile,
            "slot": team.slot_entry(slot),
            "retiredAt": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "teardown": "pending",
        }
    )
    settings.atomic_json(private / "team" / RETIRED, rows)
    return True


def unnote_retiring(private: Path, uid: int) -> None:
    """Drop a pending ledger entry if retirement was refused before termination."""
    rows = retired_slots(private)
    kept = [
        r
        for r in rows
        if not (int(str(r["uid"])) == uid and r.get("teardown") == "pending")
    ]
    if len(kept) != len(rows):
        settings.atomic_json(private / "team" / RETIRED, kept)


def prune_stack(path: Path, names: list[str], volumes: list[str]) -> bool:
    """Drop only the named service and volume entries from a Compose file."""
    if not path.is_file():
        return False
    values = json.loads(path.read_text())
    changed = False
    for section, keys in (("services", names), ("volumes", volumes)):
        items = values.get(section) or {}
        for key in keys:
            if key in items:
                del items[key]
                changed = True
    if changed:
        settings.atomic_json(path, values)
    return changed


def forget_slot(private: Path, state: Path, uid: int) -> str:  # noqa: C901 -- one ordered rollback-safe teardown
    """Stop and remove one retired worker's slot through the saved stack.

    Drops containers, Compose entries, supervisor and relay socket volumes,
    tokens, and relay configs while keeping `slot-N-store` for audit and the
    UID in the retirement ledger. Every command targets only this UID.
    """
    if uid < team.FIRST_UID:
        raise ValueError(f"Refusing to remove unowned slot user ID {uid}.")
    directory = private / "team"
    from control_plane.sandbox import dashboard_lease, zone_placement

    with team.deployment_lock(private):
        rows = retired_slots(private)
        entry = next((item for item in rows if int(str(item["uid"])) == uid), None)
        if entry is None:
            raise RuntimeError(f"Slot {uid} was not recorded before retirement.")
        if entry.get("teardown") == "done":
            return "removed"
        # Drain and block active Dashboard callers before tearing down the slot;
        # keep the same lock order as dashboard_lease.locked_slots().
        with dashboard_lease.exclusive(
            dashboard_lease.directory(private, uid),
            time.monotonic() + install_time.remaining(install_time.current().capacity),
        ):
            overlay = private / "paperclip.compose.json"
            paperclip = state / "paperclip"
            compose = paperclip / "site.compose.yaml"
            names = slot_service_names(uid)
            # Compose only reads the deployed file and refuses a name it lacks.
            deployed = defined_services(
                compose.read_text() if compose.is_file() else "", names
            )
            volumes = [f"slot-{uid}-supervisor", f"slot-{uid}-relay-sockets"]
            secret_paths = [
                directory / "secrets" / f"dashboard-{uid}",
                directory / "secrets" / f"dashboard-{uid}.dashboard",
            ]
            configs = [
                directory / f"{relay.slot_service(uid)}.cfg",
                directory / f"{relay.server_service(uid)}.cfg",
            ]
            policy_path = directory / team.POLICY
            mutable = [
                overlay,
                compose,
                directory / team.REGISTRY,
                policy_path,
                directory / zone_placement.LEDGER,
                *secret_paths,
                *configs,
            ]
            saved = teardown.snapshot(mutable)
            try:
                if deployed:
                    subprocess.run(  # noqa: S603 -- only the sandbox operator's fixed Compose files
                        [
                            *compose_command(paperclip),
                            "rm",
                            "--stop",
                            "--force",
                            *deployed,
                        ],
                        cwd=paperclip,
                        check=True,
                        stdout=sys.stderr,
                        stderr=sys.stderr,
                        timeout=teardown.TEARDOWN_SECONDS,
                    )
                for path in (overlay, compose):
                    prune_stack(path, names, volumes)
                # Compose keeps named volumes; `down --volumes` would hit every slot.
                teardown.remove_volumes(
                    [f"{VOLUME_PROJECT}_{name}" for name in volumes]
                )
                for path in (*secret_paths, *configs):
                    path.unlink(missing_ok=True)
                registered = team.entries(directory, team.REGISTRY)
                kept = [row for row in registered if slot_uid(row) != uid]
                if len(kept) != len(registered):
                    settings.atomic_json(directory / team.REGISTRY, kept)
                # Refresh the hire policy so Paperclip stops offering the retired
                # slot and drops its dashboard secret reference.
                if policy_path.is_file():
                    policy = json.loads(policy_path.read_text())
                    policy["slots"] = [
                        row for row in policy.get("slots", []) if slot_uid(row) != uid
                    ]
                    settings.atomic_json(policy_path, policy)
                # A removed UID must not keep a research-zone placement that a
                # later worker reusing its ports would inherit.
                placed = zone_placement.zones(directory)
                if uid in placed:
                    del placed[uid]
                    settings.atomic_json(
                        directory / zone_placement.LEDGER,
                        {str(key): placed[key] for key in sorted(placed)},
                    )
            except Exception:
                teardown.restore(saved)
                raise
            entry["teardown"] = "done"
            settings.atomic_json(directory / RETIRED, rows)
    return "removed"


# The older internal name stays an alias for callers outside staff remove.
retire = forget_slot


def deploy(  # noqa: PLR0913 -- the slot plus the placement it deploys
    private: Path,
    state: Path,
    source: Path,
    slot: team.Slot,
    *,
    zone: str = team.ZONE_PRIVATE,
    research_vault: str = "none",
) -> None:
    from control_plane.sandbox import dashboard_lease
    from control_plane.sandbox.install import read_inventory

    overlay = private / "paperclip.compose.json"
    saved_overlay = overlay.read_text()
    values = json.loads(saved_overlay)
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
    names = [worker]
    if zone == team.ZONE_RESEARCH:
        names += [relay.slot_service(uid), relay.server_service(uid)]
    # Compose reads JSON overlays as YAML. Use the same files and project as Ansible.
    command = compose_command(paperclip)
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
    with dashboard_lease.replacing(
        private, state, uid, existing=f'"{worker}-dashboard"' in previous
    ):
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
                # Volume init under contention can exceed 20s; keep inside 2 * OVERHEAD.
                timeout=install_time.remaining(install_time.OVERHEAD * 2),
            )
            waits = install_time.current()
            subprocess.run(  # noqa: S603 -- start precisely the new worker and relay halves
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
                timeout=install_time.remaining(waits.dashboard + install_time.OVERHEAD),
            )
            # Start it before saving the overlay, so a failure rolls the slot back.
            dashboard_lease.start_for_approvals(private, state, uid)
            settings.atomic_json(overlay, json.loads(compose.read_text()))
            experiments.ensure_worker_users(private)
        except (OSError, ValueError, subprocess.SubprocessError):
            for path, text in ((compose, previous), (overlay, saved_overlay)):
                settings.atomic_text(path, text)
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
        slot = next_slot(
            registered,
            urlsplit(policy["paperclipApiUrl"]).port,
            retired=retired_uids(private),
        )
        deploy(private, state, source, slot)
        settings.atomic_json(
            directory / team.REGISTRY,
            [*team.entries(directory, team.REGISTRY), team.slot_entry(slot)],
        )


def respond(private: Path, state: Path, request: str) -> None:
    from control_plane.sandbox import dashboard_lease

    waits = install_time.current()
    token = install_time.request_deadline.set(time.monotonic() + waits.capacity - 1)
    action = "add Hermes capacity"
    try:
        if request.startswith("admin "):
            action = "serve Dashboard request"
            dashboard_lease.serve(private, state, int(request.removeprefix("admin ")))
            return
        grow(private, state, Path.cwd(), int(request))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Could not {action}: {error}", file=sys.stderr)
        print("unavailable")
    else:
        print("ready")
    finally:
        install_time.request_deadline.reset(token)


if __name__ == "__main__":
    os.umask(0o077)
    from control_plane.sandbox import dashboard_lease

    private_arg, state_arg = map(Path, sys.argv[1:3])
    if sys.argv[3:] == ["sweep"]:
        sys.exit(dashboard_lease.sweep(private_arg, state_arg))
    respond(private_arg, state_arg, sys.stdin.readline(24))
