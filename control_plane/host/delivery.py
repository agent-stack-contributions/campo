"""Render user systemd units and default routing config for host pull-request sync."""

import json
import shlex
import sys
from pathlib import Path
from typing import Any

from control_plane.common.yaml_io import atomic_write_text
from control_plane.host.config import DeliveryConfig, HostConfig
from control_plane.routing import config as routing_config
from control_plane.systemd import ServiceSpec, TimerSpec, render_service, render_timer


def delivery_service_name(host_name: str) -> str:
    return f"campo-delivery-{host_name}.service"


def delivery_timer_name(host_name: str) -> str:
    return f"campo-delivery-{host_name}.timer"


def default_routing_path(config: HostConfig) -> Path:
    """Return the path where generated default routing settings are stored."""
    return config.state_dir / "delivery" / "routing.json"


def default_routing_config(config: HostConfig) -> dict[str, Any]:
    """Build a minimal routing JSON config from configured host Hermes profiles.

    Keeps the schema accepted by `control_plane.delivery.reconcile.load_routing`
    and `control_plane.routing.router.gather` so `--reviewer-pool` works out of
    the box without hand-writing a separate `routing.json`. Pool membership at
    runtime comes from Paperclip agent metadata (`campoRole`, `campoIdentity`,
    `campoSeniority`).
    """
    models_by_role: dict[str, list[str]] = {}
    groups: dict[str, str] = {}
    all_aliases: list[str] = []
    for profile in config.hermes.profiles:
        alias = profile.model_key or profile.model.name
        if alias not in all_aliases:
            all_aliases.append(alias)
        groups[alias] = f"{profile.model.provider}/{profile.model.name}"
        role_models = models_by_role.setdefault(profile.role, [])
        if alias not in role_models:
            role_models.append(alias)

    pools: dict[str, dict[str, Any]] = {}
    for role, aliases in sorted(models_by_role.items()):
        pools[role] = {
            "models": aliases,
            "standby": "",
            "default_tier": routing_config.DEFAULT_TIER,
            "max_open": dict(routing_config.DEFAULT_MAX_OPEN),
        }
    # Always declare the configured reviewer pool so `delivery.pool.build` accepts
    # the generated file even if profile roles use custom names.
    reviewer_pool = config.delivery.reviewer_pool
    if reviewer_pool not in pools:
        pools[reviewer_pool] = {
            "models": list(all_aliases),
            "standby": "",
            "default_tier": routing_config.DEFAULT_TIER,
            "max_open": dict(routing_config.DEFAULT_MAX_OPEN),
        }
    return {
        "enabled": True,
        "pools": pools,
        "cooldown": {
            "default_minutes": routing_config.DEFAULT_COOLDOWN_MINUTES,
            "max_hours": routing_config.DEFAULT_MAX_HOURS,
        },
        "escalate_after_hours": routing_config.DEFAULT_ESCALATE_AFTER_HOURS,
        "groups": groups,
        "local": {},
        "labels": routing_config.labels(pools),
    }


def write_default_routing(config: HostConfig) -> Path:
    """Write `<state_dir>/delivery/routing.json` atomically with mode 0600."""
    path = default_routing_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        path,
        json.dumps(default_routing_config(config), indent=2, sort_keys=True) + "\n",
        mode=0o600,
    )
    return path


def _python_executable(repo_root: Path) -> str:
    venv_python = repo_root / ".venv" / "bin" / "python"
    if venv_python.is_file():
        return str(venv_python)
    return sys.executable or "/usr/bin/python3"


def delivery_service_unit(
    config: HostConfig,
    repo_root: Path,
    *,
    routing_file: Path | None = None,
) -> str:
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
    if gp.token_file is not None:
        argv.extend(["--git-token-file", str(gp.token_file)])
    if delivery.lead:
        argv.extend(["--lead", delivery.lead])
    effective_routing = (
        routing_file if routing_file is not None else delivery.routing_file
    )
    if effective_routing is not None:
        argv.extend(["--routing", str(effective_routing)])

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
