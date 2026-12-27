"""Host side of `campo sandbox doctor`: build the guest request and run it."""

import json
import subprocess
from typing import TYPE_CHECKING, Any

from control_plane.sandbox import doctor_resources, runner_doctor, vault
from control_plane.sandbox.release import entrypoint

if TYPE_CHECKING:
    from control_plane.sandbox.cli import Sandbox


def run(lab: "Sandbox") -> None:
    """Run the read-only checks in the guest. Its report streams to the terminal."""
    if lab.instance_status() != "Running":
        raise RuntimeError("Start the sandbox before running doctor.")
    config = lab.read()
    source = lab.source(config)
    if not lab.supports_doctor(source):
        raise RuntimeError("This sandbox's Campo revision has no doctor. Upgrade it.")
    request: dict[str, Any] = {}
    if config.get("project_tools"):
        if not lab._supports(source, "doctor_tools"):
            raise RuntimeError("Upgrade Campo to run hosted tool checks in doctor.")
        request["tool_names"] = sorted(config["project_tools"])
    if config.get("delivery"):
        request["delivery"] = config["delivery"]
    if config.get("files"):
        request["files"] = vault.applied_files(config)
    if (host_resources := doctor_resources.read_host_cgroup()) is not None:
        request["host_resources"] = host_resources
    if (runner := runner_doctor.doctor_request(lab)) is not None:
        request["runner"] = runner
    lab._show_recovery(source, config)
    try:
        lab.guest(*entrypoint(source, "doctor"), data=json.dumps(request).encode())
    except subprocess.CalledProcessError as error:
        # The guest has already printed which checks failed and how to fix them.
        raise SystemExit(error.returncode) from None
