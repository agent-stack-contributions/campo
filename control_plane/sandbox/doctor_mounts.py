"""Check shared mounts inside the running containers as their workers."""

import json
import subprocess
from pathlib import Path

from control_plane.sandbox import team, vault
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
            results_.append(worker_result("paperclip", service, str(uid), zone))
    return results_
