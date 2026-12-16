"""Systemd unit and timer reconciliation for `campo-merge`."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from control_plane.common import yaml_io
from control_plane.sandbox import install, merger, team
from control_plane.systemd import ServiceSpec, TimerSpec, render_service, render_timer

DIRECTORY = "delivery"
ENVIRONMENT = "delivery.env"
MERGE_UNIT = "campo-delivery-merge"
MERGE_SERVICE = f"{MERGE_UNIT}.service"
MERGE_TIMER = f"{MERGE_UNIT}.timer"
MERGE_ENVIRONMENT = "delivery-merge.env"


def merge_units(options: Any, environment: Path) -> dict[str, str]:
    """The oneshot that lets `campo-merge` land a pull request, and its timer."""
    service = render_service(
        ServiceSpec(
            description="Land approved Campo pull requests as campo-merge",
            after=("network-online.target",),
            working_directory=install.ROOT,
            environment_files=(str(environment),),
            exec_start=options.merge_command(),
            umask="0077",
            no_new_privileges="true",
        )
    )
    timer = render_timer(
        TimerSpec(
            description="Wake the Campo merge service",
            on_boot_sec="3min",
            on_unit_active_sec="2min",
            randomized_delay_sec="20s",
            persistent=True,
            unit=MERGE_SERVICE,
        )
    )
    return {MERGE_SERVICE: service, MERGE_TIMER: timer}


def _stage(directory: Path, name: str, content: str) -> bool:
    path = directory / name
    if path.is_file() and path.read_text() == content:
        return False
    install.run("sudo", "tee", str(path), data=content, capture=True)
    return True


def merge_enable(directory: Path, options: Any, private: Path) -> None:
    """Install the merge timer, with `campo-merge`'s token in its own env file."""
    delivery = private / DIRECTORY
    environment = delivery / MERGE_ENVIRONMENT
    keep = (delivery / ENVIRONMENT).read_text().splitlines()
    shared = [line for line in keep if line.startswith("PAPERCLIP_")]
    token = (delivery / merger.TOKEN).read_text().strip()
    yaml_io.atomic_write_text(
        environment, "\n".join([*shared, f"CAMPO_MERGE_TOKEN={token}", ""]), mode=0o600
    )
    changed = False
    for name, content in merge_units(options, environment).items():
        changed = _stage(directory, name, content) or changed
    if changed:
        install.run("sudo", "systemctl", "daemon-reload")
    install.run("sudo", "systemctl", "enable", "--now", MERGE_TIMER)


def merge_disable(directory: Path, private: Path) -> None:
    """Stop and remove the merge timer and its environment file."""
    (private / DIRECTORY / MERGE_ENVIRONMENT).unlink(missing_ok=True)
    present = [
        directory / name
        for name in (MERGE_SERVICE, MERGE_TIMER)
        if (directory / name).is_file()
    ]
    if not present:
        return
    install.run("sudo", "systemctl", "disable", "--now", MERGE_TIMER)
    install.run("sudo", "rm", "-f", *(str(path) for path in present))
    install.run("sudo", "systemctl", "daemon-reload")


def apply_merge(
    conf: dict[str, Any] | None,
    private: Path,
    options: Any,
    directory: Path,
    forge: Callable[[], Any] | None,
) -> str:
    """Reconcile `campo-merge` with `delivery.autonomous_merge`: on, or fully off.

    Off removes the account from the merge allowlist first, then revokes its token
    and stops its timer, so a failure part-way leaves it with less power, never more.
    """
    repository = team.admitted_repository(private / "team")
    server = forge() if forge and repository else None
    if merger.enabled(conf) and options is not None and server and repository:
        (private / DIRECTORY).mkdir(mode=0o700, exist_ok=True)
        merger.enable(private / DIRECTORY, server, repository)
        merger.protect(server, repository, private)
        merge_enable(directory, options, private)
        return "enabled"
    token = private / DIRECTORY / merger.TOKEN
    if server and repository and (token.is_file() or merger.exists(server)):
        token.unlink(missing_ok=True)
        merger.protect(server, repository, private)
    merger.disable(private / DIRECTORY, server)
    merge_disable(directory, private)
    return "disabled"
