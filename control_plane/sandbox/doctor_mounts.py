"""Check each worker's mounts and network placement from its container."""

import json
import subprocess
from pathlib import Path
from typing import Any

from control_plane.sandbox import doctor_worker, relay, team, vault
from control_plane.sandbox.doctor_result import Result
from control_plane.sandbox.install import PROFILE, read_inventory
from control_plane.sandbox.services import container, docker

# Execute the operator's code in the worker's mount namespace, without importing
# from the worker's home or trusting its environment.
PROBE = """
import os
import sys

mode, *paths = sys.argv[1:]
failed = []
if mode == "private":
    path, = paths
    with open("/proc/self/mountinfo", encoding="utf-8") as mounts:
        options = [fields[5].split(",") for fields in map(str.split, mounts)
                   if fields[4] == path]
    if len(options) != 1 or "ro" not in options[0]:
        failed.append(f"{path} is not mounted read-only")
    elif not os.access(path, os.R_OK | os.X_OK):
        failed.append(f"{path} is not readable")
else:
    for path in paths:
        try:
            os.lstat(path)
        except FileNotFoundError:
            continue
        except OSError:
            failed.append(f"could not verify that {path} is absent")
        else:
            failed.append(f"{path} is present")
print("; ".join(failed))
"""

# Reads the running container's network mode, its networks and its resolver.
INSPECT = (
    "{{json .HostConfig.NetworkMode}}"
    " {{json .NetworkSettings.Networks}}"
    " {{json .HostConfig.Dns}}"
)
TEAM_BRIDGE = "campo-team"


def worker_result(project: str, service: str, uid: str, zone: str) -> Result:
    kinds: tuple[str, ...]
    if zone == "private":
        kinds = ("staging",)
        passed = "staging is mounted read-only and readable"
    elif zone == "research":
        kinds = ("inputs", "outputs")
        passed = "inputs and outputs are absent"
    else:
        raise ValueError(f"Unknown worker zone: {zone}")
    subject = f"{service} ({zone}, UID {uid})"
    try:
        failed = docker(
            "exec",
            "--user",
            uid,
            container(project, service),
            "/opt/hermes/.venv/bin/python",
            "-I",
            "-c",
            PROBE,
            zone,
            *(vault.FOLDERS[kind]["worker"] for kind in kinds),
        ).strip()
    except (OSError, RuntimeError, subprocess.SubprocessError):
        failed = "could not run the mount check as the worker"
    return Result(
        "worker mounts",
        subject,
        not failed,
        failed or passed,
        "Check the sandbox's worker mounts and apply it again." if failed else "",
    )


def live_failures(project: str, service: str, zone: str) -> list[str]:
    """What the running container says about where it is attached."""
    try:
        mode, networks, resolvers = docker(
            "inspect", "--format", INSPECT, container(project, service)
        ).split(" ", 2)
        # `{{json .HostConfig.NetworkMode}}` prints a JSON string, so the mode
        # arrives quoted; unquote it before matching `container:`.
        running = json.loads(mode) or ""
        attached = list(json.loads(networks) or {})
        dns = json.loads(resolvers) or []
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return [f"could not inspect where {service} runs"]
    research = [name for name in attached if name.endswith(relay.RESEARCH_BRIDGE)]
    if zone == "research":
        failed = []
        if len(research) != len(attached) or not research:
            # Anything else here is a private bridge Paperclip also answers on.
            failed.append(f"{service} is not on {relay.RESEARCH_BRIDGE} alone")
        if dns != [relay.RESEARCH_DNS]:
            failed.append(f"{service} does not resolve through {relay.RESEARCH_DNS}")
        return failed
    if research or not running.startswith("container:"):
        return [f"{service} does not share Paperclip's network"]
    return []


def zone_result(
    service: str,
    uid: str,
    zone: str,
    worker: dict[str, Any],
    *,
    skip: str = "",
) -> Result:
    """Compare one slot's placement with the bridge its zone asks for."""
    if zone == "research":
        failed = []
        if worker.get("network_mode") or worker.get("networks") != [
            relay.RESEARCH_BRIDGE
        ]:
            failed.append(f"{service} is not attached to {relay.RESEARCH_BRIDGE} only")
        if worker.get("dns") != [relay.RESEARCH_DNS]:
            failed.append(f"{service} does not carry the guest resolver")
        passed = (
            f"runs on {relay.RESEARCH_BRIDGE} with the guest resolver "
            f"{relay.RESEARCH_DNS}"
        )
    else:
        failed = []
        if worker.get("network_mode") != "service:server" or worker.get("dns"):
            failed.append(f"{service} does not share Paperclip's network")
        passed = "shares Paperclip's network"
    if skip and not failed:
        return doctor_worker.unavailable(
            "worker zone", f"{service} ({zone}, UID {uid})", skip
        )
    if not skip:
        failed.extend(live_failures("paperclip", service, zone))
    return Result(
        "worker zone",
        f"{service} ({zone}, UID {uid})",
        not failed,
        "; ".join(failed) or passed,
        "Check the sandbox's network zones and apply it again." if failed else "",
    )


def results(private: Path) -> list[Result]:
    workers = team.slots(private)
    results_ = []
    inventory = read_inventory(private / "inventory.json")
    if any(
        role["profile"] == PROFILE
        for role in inventory["stack_components"].get("hermes", {}).get("roles", [])
    ):
        results_.append(worker_result("hermes", PROFILE, "hermes", "private"))
    if workers:
        overlay = json.loads((private / "paperclip.compose.json").read_text())
        for uid, _, _ in workers:
            service = f"slot-{uid}"
            labels = overlay["services"][service].get("labels", {})
            zone = labels.get(vault.ZONE_LABEL, "private")
            with doctor_worker.checking(private, uid) as reason:
                if reason == doctor_worker.PARKED:
                    results_.append(Result("worker health", service, True, "parked"))
                results_.append(
                    doctor_worker.unavailable(
                        "worker mounts", f"{service} ({zone}, UID {uid})", reason
                    )
                    if reason
                    else worker_result("paperclip", service, str(uid), zone)
                )
                results_.append(
                    zone_result(
                        service,
                        str(uid),
                        zone,
                        overlay["services"][service],
                        skip=reason,
                    )
                )
    return results_
