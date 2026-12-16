"""Render user systemd units for connected-host pull-request review sync and routing."""

import shlex
import sys
from pathlib import Path

from control_plane.host.config import DeliveryConfig, HostConfig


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
    """Render a oneshot user systemd service running `review_wake.reconcile`."""
    delivery: DeliveryConfig = config.delivery
    gp = config.git_provider
    python_bin = _python_executable(repo_root)
    argv = [
        python_bin,
        "-m",
        "control_plane.review_wake.reconcile",
        "--git-provider",
        gp.kind,
        "--git-url",
        gp.url,
        "--repository",
        gp.repository,
        "--company",
        delivery.company_id,
        "--project",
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

    lines = [
        "[Unit]",
        f"Description=Campo pull-request review sync and routing ({config.name})",
        "After=network-online.target",
        "",
        "[Service]",
        "Type=oneshot",
        f"WorkingDirectory={repo_root}",
        f"Environment=PAPERCLIP_API_URL=http://127.0.0.1:{config.paperclip.port}",
    ]
    if delivery.env_file is not None:
        lines.append(f"EnvironmentFile=-{delivery.env_file}")
    lines.extend(
        [
            f"ExecStart={shlex.join(argv)}",
            "",
        ]
    )
    return "\n".join(lines)


def delivery_timer_unit(config: HostConfig) -> str:
    """Render a user systemd timer triggering the delivery reconciler service."""
    interval = config.delivery.interval_minutes
    service_name = delivery_service_name(config.name)
    return "\n".join(
        [
            "[Unit]",
            f"Description=Run Campo pull-request sync every {interval} min ({config.name})",
            "",
            "[Timer]",
            # Wait one minute after boot so Paperclip and Hermes finish starting before
            # the first sync tick; OnUnitActiveSec prevents overlapping runs.
            "OnBootSec=1min",
            f"OnUnitActiveSec={interval}min",
            f"Unit={service_name}",
            "Persistent=true",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ]
    )
