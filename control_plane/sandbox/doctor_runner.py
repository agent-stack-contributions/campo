"""The pinned check image, verified on the Runner VM rather than the sandbox.

Checks run in the separate Runner VM, whose Docker daemon loads the pinned
image at boot, so probing the sandbox's own Docker host reports a healthy
Runner as missing. The Runner VM has no inbound path, so doctor cannot probe
its daemon directly: it checks the Runner setup the host recorded when the
VM was created (`runner_doctor.recorded_setup`, passed in by `Sandbox.doctor`).
That record is written before the VM starts, so it is the intended setup,
not proof the boot loaded the image: a recorded pass also requires the VM
to be confirmed running, and an unreadable VM state skips rather than passes.
An explicit `docker_host` (CAMPO_RUNNER_DOCKER_HOST) still probes with
`docker -H` for operators who expose a daemon; with neither a host nor a
recorded setup, the check skips rather than probing the wrong host. Doctor
doesn't build the image.
"""

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from control_plane.sandbox.doctor_result import Result
from control_plane.sandbox.services import docker

CHECK_IMAGE_PIN = "config/catalog/check-image.yml"
UNBUILT = "unbuilt"


def pinned_image(root: Path) -> str | None:
    """The check image ID recorded in the pin, or None when it has no build yet."""
    path = root / CHECK_IMAGE_PIN
    if not path.is_file():
        return None
    match = re.search(r"^  image_id: (\S+)$", path.read_text(), re.M)
    return match.group(1) if match and match.group(1) != UNBUILT else None


def _recorded_results(
    image: str, record: dict[str, Any], running: bool | None
) -> list[Result]:
    """Pass only when the record holds the pin and the Runner VM is running.

    The record is written by `runner create` before the VM starts, so a
    matching record alone (for example one left by a failed create) is
    intent, not proof. A stopped VM fails, an unreadable VM state skips,
    and only a confirmed-running VM with a matching record passes.
    """
    if running is False:
        return [
            Result(
                "check-environment",
                "check image",
                False,
                "the Runner VM is not running, so the check image is not available",
                "Start the Runner VM, or recreate it with "
                "`campo sandbox runner create` so it loads the pinned image.",
            )
        ]
    recorded = record.get("images")
    recorded_image = (
        recorded.get("campo-offline") if isinstance(recorded, dict) else None
    )
    if recorded_image != image:
        found = recorded_image or "no check image"
        return [
            Result(
                "check-environment",
                "check image",
                False,
                f"the recorded Runner setup holds {found}, not the pinned {image}",
                "Recreate the Runner VM with `campo sandbox runner create` so it "
                "loads the pinned check image.",
            )
        ]
    if running is None:
        return [
            Result(
                "check-environment",
                "check image",
                True,
                f"{image} recorded for the Runner VM, but its running state "
                "could not be read, so the check image is unchecked",
                "Check the Runner VM is running, or recreate it with "
                "`campo sandbox runner create` so it loads the pinned image.",
                skipped=True,
            )
        ]
    return [
        Result(
            "check-environment",
            "check image",
            True,
            f"{image} recorded for the Runner VM (its own Docker daemon) "
            "and the VM is running",
        )
    ]


def check_image_results(
    root: Path,
    inspect: Callable[[str], None] | None = None,
    docker_host: str | None = None,
    *,
    runner_record: dict[str, Any] | None = None,
    runner_running: bool | None = None,
) -> list[Result]:
    """Check the pinned check image on the Runner VM."""
    if not (root / CHECK_IMAGE_PIN).is_file():
        return [
            Result(
                "check-environment",
                "check image",
                True,
                f"no {CHECK_IMAGE_PIN} in this revision, so image readiness is unchecked",
                f"Add {CHECK_IMAGE_PIN} with a pinned check image ID to enable this check.",
                skipped=True,
            )
        ]
    image = pinned_image(root)
    if image is None:
        return [
            Result(
                "check-environment",
                "check image",
                False,
                f"{CHECK_IMAGE_PIN} has no built image",
                "Build it with components/build/build.sh check TAG and "
                "record the image ID in the pin.",
            )
        ]
    if docker_host and docker_host != "-":
        return _probe(image, inspect, docker_host)
    if runner_record is not None:
        return _recorded_results(image, runner_record, runner_running)
    if not docker_host:
        return [
            Result(
                "check-environment",
                "check image",
                True,
                "the Runner VM's Docker host is not known to doctor, so the "
                "check image on the Runner VM is unchecked",
                "Create the Runner VM with `campo sandbox runner create`, or "
                "set CAMPO_RUNNER_DOCKER_HOST to a reachable Docker daemon.",
                skipped=True,
            )
        ]

    return [
        Result(
            "check-environment",
            "check image",
            True,
            "the Runner VM's Docker host is not known to doctor, so the "
            "check image on the Runner VM is unchecked",
            "Create the Runner VM with `campo sandbox runner create`, or "
            "set CAMPO_RUNNER_DOCKER_HOST to a reachable Docker daemon.",
            skipped=True,
        )
    ]


def _probe(
    image: str,
    inspect: Callable[[str], None] | None,
    docker_host: str,
) -> list[Result]:
    def inspect_on_runner(value: str) -> None:
        docker("-H", docker_host, "image", "inspect", value)

    try:
        (inspect or inspect_on_runner)(image)
    except (RuntimeError, OSError) as error:
        return [
            Result(
                "check-environment",
                "check image",
                False,
                f"{image} is not reachable on the Runner's Docker host "
                f"{docker_host} ({error})",
                "Load or pull the pinned image on the Runner VM's Docker host, "
                "or recreate the Runner VM with `campo sandbox runner create` "
                "so it loads the pinned image again.",
            )
        ]
    return [Result("check-environment", "check image", True, image)]
