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
        "--profile",
        "parked",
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
    worker = f"slot-{uid}"
    return [
        worker,
        f"{worker}-dashboard",
        f"{worker}-store",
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


# The slots whose worker identity has been retired, and which step of their
# teardown has finished. The file stays after teardown so a slot user ID is
# never handed out twice, even when its ports are reused.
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
    for item in retired_slots(private):
        if item.get("identity") == identity:
            return int(str(item["uid"]))
    return None


def note_retiring(
    private: Path, slot: team.Slot, identity: str, *, profile: str | None = None
) -> None:
    """Record the slot before Paperclip clears the agent's profile binding.

    The caller holds the deployment lock. A repeated removal of the same
    identity keeps the first entry, so an interrupted teardown resumes.
    """
    rows = retired_slots(private)
    if any(int(str(item["uid"])) == slot[0] for item in rows):
        return
    rows.append(
        {
            "uid": slot[0],
            "identity": identity,
            "profile": profile,
            "slot": team.slot_entry(slot),
            "retiredAt": datetime.now(UTC)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z"),
            "teardown": "pending",
        }
    )
    settings.atomic_json(private / "team" / RETIRED, rows)


def prune_stack(path: Path, names: list[str], volumes: list[str]) -> bool:
    """Drop only the named service and volume entries from a Compose file."""
    if not path.is_file():
        return False
    values = json.loads(path.read_text())
    changed = False
    services = values.get("services") or {}
    for name in names:
        if name in services:
            del services[name]
            changed = True
    declared = values.get("volumes") or {}
    for name in volumes:
        if name in declared:
            del declared[name]
            changed = True
    if changed:
        settings.atomic_json(path, values)
    return changed


def forget_slot(private: Path, state: Path, uid: int) -> str:  # noqa: C901, PLR0912, PLR0915 -- one ordered rollback-safe teardown
    """Stop and remove one retired worker's slot through the saved stack.

    Containers and their Compose entries go first, then the per-slot
    supervisor and relay socket volumes, the token files and the relay
    configs. The `slot-N-store` volume is kept: it holds the Hermes profile
    with `active/` and `retired/` for audit. Paperclip's hire policy and the
    slot registries are refreshed in the same locked step. The UID stays in
    the retirement ledger so it is never assigned again, and every command
    names only this UID's resources so a re-run is safe and no other slot is
    touched.
    """
    if uid < team.FIRST_UID:
        raise ValueError(f"Refusing to remove unowned slot user ID {uid}.")
    directory = private / "team"
    from control_plane.sandbox import worker_parking, worker_runtime, zone_placement

    with team.deployment_lock(private):
        rows = retired_slots(private)
        entry = next((item for item in rows if int(str(item["uid"])) == uid), None)
        if entry is None:
            raise RuntimeError(f"Slot {uid} was not recorded before retirement.")
        if entry.get("teardown") == "done":
            return "removed"
        overlay = private / "paperclip.compose.json"
        paperclip = state / "paperclip"
        compose = paperclip / "site.compose.yaml"
        candidates = slot_service_names(uid)
        names: list[str] = []
        for path in (overlay, compose):
            if path.is_file():
                text = path.read_text()
                for name in defined_services(text, candidates):
                    if name not in names:
                        names.append(name)
        names = [name for name in candidates if name in names]
        volumes = [
            f"slot-{uid}-supervisor",
            f"slot-{uid}-relay-sockets",
        ]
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
            if names and compose.is_file():
                subprocess.run(  # noqa: S603 -- only the sandbox operator's fixed Compose files
                    [*compose_command(paperclip), "rm", "--stop", "--force", *names],
                    cwd=paperclip,
                    check=True,
                    stdout=sys.stderr,
                    stderr=sys.stderr,
                    timeout=teardown.TEARDOWN_SECONDS,
                )
            for path in (overlay, compose):
                prune_stack(path, names, volumes)
            # Compose removes containers without touching named volumes, and
            # `down --volumes` would hit every slot. Remove only this slot's
            # supervisor and relay socket volumes; the store volume is kept.
            volume_names = [
                f"{VOLUME_PROJECT}_slot-{uid}-supervisor",
                f"{VOLUME_PROJECT}_slot-{uid}-relay-sockets",
                # relay.attach declares the socket volume in Compose.
            ]
            teardown.remove_volumes(volume_names)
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
            worker_runtime.mark(private, uid, stopped=False)
            worker_parking.retire(private, entry["slot"])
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
    from control_plane.sandbox import dashboard_lease, worker_runtime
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
                # Initializing the named volume on disk/CPU contention can exceed 20s;
                # keep this inside Waits.capacity's 2 * OVERHEAD allowance.
                timeout=install_time.remaining(install_time.OVERHEAD * 2),
            )
            worker_runtime.mark(private, uid, stopped=False)
            worker_runtime.start(private, state, names)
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
    from control_plane.sandbox import dashboard_lease, worker_runtime

    waits = install_time.current()
    # A full burst of 16 wakes at two per 95 seconds can take 760 s.
    # Only ensure has the longer dispatch wait. Leave time to send the reply.
    budget = waits.service if request.startswith("ensure ") else waits.capacity
    token = install_time.request_deadline.set(time.monotonic() + budget - 1)
    action = "add Hermes capacity"
    try:
        if request.startswith("admin "):
            action = "serve Dashboard request"
            dashboard_lease.serve(private, state, int(request.removeprefix("admin ")))
            return
        if request.startswith(("ensure ", "park ")):
            verb, _, port = request.removesuffix("\n").partition(" ")
            action = f"{verb} Hermes worker"
            if not request.endswith("\n") or not (port.isascii() and port.isdecimal()):
                raise ValueError("Invalid gateway port")
            worker_runtime.request(private, state, verb, int(port))
        else:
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
