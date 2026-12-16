"""Render user systemd units for connected-host pull-request review sync and routing."""

import shlex
import sys
from pathlib import Path

from control_plane.host.config import DeliveryConfig, HostConfig
from control_plane.systemd import ServiceSpec, TimerSpec, render_service, render_timer


def delivery_service_name(host_name: str) -> str:
    return f"campo-delivery-{host_name}.service"


def delivery_timer_name(host_name: str) -> str:
    return f"campo-delivery-{host_name}.timer"


def _python_executable(repo_root: Path) -> str:
    venv_python = repo_root / ".venv" / "bin" / "python"
    if venv_python.is_file():
        return str(venv_python)
    return sys.executable or "/usr/bin/python3"


def delivery_service_unit(config: HostConfig, repo_root: Path) -> str:
    """Render a oneshot user systemd service running `delivery.reconcile`."""
    delivery: DeliveryConfig = config.delivery
    gp = config.git_provider
    python_bin = _python_executable(repo_root)
    argv = [
        python_bin,
        "-m",
        "control_plane.delivery.reconcile",
        "--git-provider",
        gp.kind,
        "--git-url",
        gp.url,
        "--repository",
        gp.repository,
        "--company-id",
        delivery.company_id,
        "--project-id",
        delivery.project_id,
        "--reviewer-pool",
        delivery.reviewer_pool,
        "--sla-hours",
        str(delivery.sla_hours),
    ]
    if delivery.lead:
        argv.extend(["--lead", delivery.lead])
    if delivery.routing_file is not None:
        argv.extend(["--routing", str(delivery.routing_file)])

    env_files = (f"-{delivery.env_file}",) if delivery.env_file is not None else ()
    return render_service(
        ServiceSpec(
            description=f"Campo pull-request review sync and routing ({config.name})",
            after=("network-online.target",),
            working_directory=repo_root,
            environment=(
                ("PAPERCLIP_API_URL", f"http://127.0.0.1:{config.paperclip.port}"),
            ),
            environment_files=env_files,
            exec_start=shlex.join(argv),
        )
    )


def delivery_timer_unit(config: HostConfig) -> str:
    """Render a user systemd timer triggering the delivery reconciler service."""
    interval = config.delivery.interval_minutes
    # Wait one minute after boot so Paperclip and Hermes finish starting before
    # the first sync tick; OnUnitActiveSec prevents overlapping runs.
    return render_timer(
        TimerSpec(
            description=f"Run Campo pull-request sync every {interval} min ({config.name})",
            unit=delivery_service_name(config.name),
            on_boot_sec="1min",
            on_unit_active_sec=f"{interval}min",
            persistent=True,
        )
    )
