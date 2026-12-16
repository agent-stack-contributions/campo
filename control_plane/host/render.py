"""Render connected-host Compose files, Hermes profiles, and user systemd units."""

import os
import secrets
from pathlib import Path
from typing import Any

import yaml

from control_plane.host.config import HermesProfile, HostConfig
from control_plane.host.delivery import (
    delivery_service_name,
    delivery_service_unit,
    delivery_timer_name,
    delivery_timer_unit,
)
from control_plane.host.practices import compose_soul, write_host_skills

CONTAINER_SKILLS_DIR = "/opt/campo-skills"

REPO_ROOT = Path(__file__).resolve().parents[2]
PINS_FILE = REPO_ROOT / "components" / "build" / "pins.env"
CATALOG_FILE = REPO_ROOT / "config" / "catalog" / "components.yml"


def _read_pins(root: Path = REPO_ROOT) -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in (
        (root / "components" / "build" / "pins.env")
        .read_text(encoding="utf-8")
        .splitlines()
    ):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        pins[key.strip()] = value.strip()
    return pins


def pinned_images(root: Path = REPO_ROOT) -> dict[str, str]:
    """Return pinned GHCR Paperclip, Hermes, and Postgres image references."""
    pins = _read_pins(root)
    catalog = yaml.safe_load(
        (root / "config" / "catalog" / "components.yml").read_text(encoding="utf-8")
    )["stack_catalog"]
    registry = pins["CAMPO_IMAGE_REGISTRY"]
    paperclip_digest = pins["CAMPO_PAPERCLIP_REPORTING_LINE_IMAGE"]
    hermes_digest = pins.get("CAMPO_HERMES_MANAGED_IMAGE")
    return {
        "paperclip": f"{registry}/paperclip-reporting-line@{paperclip_digest}",
        "paperclip_db": str(catalog["paperclip"]["database_image"]),
        "hermes_managed": (
            f"{registry}/hermes-managed@{hermes_digest}"
            if hermes_digest
            else str(catalog["hermes"]["image"])
        ),
    }


def _write_private_once(path: Path, content: str) -> bool:
    """Create a 0600 file only if it does not exist; never clobber existing secrets."""
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)
    return True


def paperclip_compose(config: HostConfig, images: dict[str, str]) -> dict[str, Any]:
    """Build Paperclip Docker Compose referencing host.docker.internal for host Hermes."""
    port = config.paperclip.port
    image = config.paperclip.image or images["paperclip"]
    return {
        "services": {
            "db": {
                "image": images["paperclip_db"],
                "volumes": ["pgdata:/var/lib/postgresql"],
                "environment": {
                    "PGDATA": "/var/lib/postgresql",
                    "POSTGRES_USER": "paperclip",
                    "POSTGRES_DB": "paperclip",
                    "POSTGRES_PASSWORD": "${PAPERCLIP_DB_PASSWORD:?Set database password}",
                },
                "healthcheck": {
                    "test": [
                        "CMD",
                        "pg_isready",
                        "-h",
                        "127.0.0.1",
                        "-U",
                        "paperclip",
                        "-d",
                        "paperclip",
                    ],
                    "interval": "5s",
                    "timeout": "3s",
                    "retries": 12,
                },
                "restart": "unless-stopped",
            },
            "server": {
                "image": image,
                "stop_grace_period": "120s",
                "depends_on": {"db": {"condition": "service_healthy"}},
                # Lets containerized Paperclip reach native host Hermes gateways
                # listening on the host without disabling container networking.
                "extra_hosts": ["host.docker.internal:host-gateway"],
                "ports": [f"127.0.0.1:{port}:{port}"],
                "environment": {
                    "PORT": str(port),
                    "DATABASE_URL": "${PAPERCLIP_DATABASE_URL:?Set database URL}",
                    "BETTER_AUTH_SECRET": "${BETTER_AUTH_SECRET:?Set BETTER_AUTH_SECRET}",
                    "PAPERCLIP_PUBLIC_URL": config.paperclip.public_url,
                    # Paperclip's Better Auth layer requires explicit base-URL mode pinned
                    # to PAPERCLIP_PUBLIC_URL when accessed over loopback port-forwards or
                    # reverse proxies; changing this mode or mismatching public_url breaks
                    # auth callback and session redirects.
                    "PAPERCLIP_AUTH_BASE_URL_MODE": "explicit",
                    "PAPERCLIP_AUTH_PUBLIC_BASE_URL": config.paperclip.public_url,
                    "PAPERCLIP_DEPLOYMENT_MODE": "authenticated",
                    "PAPERCLIP_DEPLOYMENT_EXPOSURE": "private",
                    # Keep the heartbeat scheduler enabled by default so assigned tasks and
                    # recurring routines wake Hermes gateways without manual triggers.
                    # Disabling it stops automatic heartbeats and routines (useful only for
                    # UI-only checks without background LLM spend).
                    "HEARTBEAT_SCHEDULER_ENABLED": "true",
                },
                "volumes": ["paperclip:/paperclip"],
                "healthcheck": {
                    "test": [
                        "CMD",
                        "node",
                        "-e",
                        (
                            "fetch('http://127.0.0.1:' + (process.env.PORT || 3100) "
                            "+ '/api/health').then(async r => { if (!r.ok || "
                            "(await r.json()).status !== 'ok') process.exit(1); })"
                            ".catch(() => process.exit(1))"
                        ),
                    ],
                    "interval": "5s",
                    "timeout": "4s",
                    "retries": 12,
                    "start_period": "120s",
                },
                # Matches deploy/roles/component/templates/paperclip.compose.yml.j2: caps
                # runaway child processes while leaving headroom for the Node server,
                # plugin workers, and concurrent requests. Exceeding this limit fails new
                # process spawns with EAGAIN; retest under concurrent load before lowering.
                "pids_limit": 2048,
                "restart": "unless-stopped",
            },
        },
        "volumes": {"pgdata": {}, "paperclip": {}},
    }


def hermes_profile_config(
    profile: HermesProfile, *, skills_dir: str | None = None
) -> dict[str, Any]:
    """Minimal Hermes config.yaml keeping Hermes defaults and explicit model binding."""
    model: dict[str, Any] = {
        "provider": profile.model.provider,
        "default": profile.model.name,
    }
    if profile.model.base_url:
        model["base_url"] = profile.model.base_url
    if profile.model.reasoning_effort:
        model["reasoning_effort"] = profile.model.reasoning_effort
    cfg: dict[str, Any] = {"model": model, "gateway": {"standalone": True}}
    if skills_dir:
        # Depends on Hermes `skills.external_dirs` support (verified on the pinned
        # CAMPO_HERMES_MANAGED_IMAGE in components/build/pins.env). If absent in a
        # different Hermes version, skills silently stop loading; verify with
        # `hermes skills list` and `tools.skills_tool.skill_view` before bumping Hermes.
        cfg["skills"] = {"external_dirs": [skills_dir]}
    return cfg


def systemd_unit_name(host_name: str, profile_id: str) -> str:
    return f"campo-hermes-{host_name}-{profile_id}.service"


def hermes_systemd_unit(
    config: HostConfig,
    profile: HermesProfile,
    profile_dir: Path,
    gateway_env: Path,
) -> str:
    """Render a user systemd unit for one native host Hermes identity."""
    lines = [
        "[Unit]",
        f"Description=Campo Hermes identity {profile.name} ({config.name}/{profile.id})",
        "After=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"WorkingDirectory={profile_dir}",
        f"Environment=HERMES_HOME={profile_dir}",
        f"Environment=API_SERVER_HOST={config.hermes.listen_host}",
        f"Environment=API_SERVER_PORT={profile.port}",
        f"Environment=PAPERCLIP_API_URL=http://127.0.0.1:{config.paperclip.port}",
    ]
    if config.zulip.enabled:
        lines.append(f"Environment=ZULIP_SITE={config.zulip.url}")
    lines.append(f"EnvironmentFile={gateway_env}")
    if profile.env_file is not None:
        lines.append(f"EnvironmentFile=-{profile.env_file}")
    # Systemd requires an absolute path in ExecStart; wrap bare command names with
    # /usr/bin/env so the unit passes `systemd-analyze verify` while resolving PATH.
    exe = config.hermes.executable
    exec_start = (
        f"{exe} gateway run"
        if Path(exe).is_absolute()
        else f"/usr/bin/env {exe} gateway run"
    )
    lines.extend(
        [
            f"ExecStart={exec_start}",
            "Restart=on-failure",
            "RestartSec=5",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )
    return "\n".join(lines)


def hermes_container_compose(
    config: HostConfig,
    images: dict[str, str],
    hermes_root: Path,
    *,
    skills_root: Path | None = None,
) -> dict[str, Any]:
    """Render Docker Compose when `hermes.runtime: container` is selected."""
    image = config.hermes.image or images["hermes_managed"]
    services: dict[str, Any] = {}
    for profile in config.hermes.profiles:
        profile_dir = hermes_root / profile.id
        env: dict[str, str] = {
            "HERMES_HOME": "/opt/data",
            "HOME": "/opt/data",
            # Matches deploy/roles/component/templates/hermes.compose.yml.j2: stops the
            # pinned Hermes image from running its interactive config-migration pass and
            # rewriting Campo's minimal config.yaml in place on container startup. Test a
            # fresh container boot against an upgraded Hermes image before removing this.
            "HERMES_SKIP_CONFIG_MIGRATION": "1",
            # Container-internal bind only; host port mapping restricts exposure to listen_host.
            "API_SERVER_HOST": "0.0.0.0",  # noqa: S104 -- host port binds listen_host
            "API_SERVER_PORT": str(profile.port),
            "PAPERCLIP_API_URL": f"http://host.docker.internal:{config.paperclip.port}",
        }
        if config.zulip.enabled:
            env["ZULIP_SITE"] = config.zulip.url
        volumes = [f"{profile_dir}:/opt/data"]
        if skills_root is not None:
            volumes.append(f"{skills_root}:{CONTAINER_SKILLS_DIR}:ro")
        svc: dict[str, Any] = {
            "image": image,
            "command": ["gateway", "run"],
            "ports": [f"{config.hermes.listen_host}:{profile.port}:{profile.port}"],
            "environment": env,
            "extra_hosts": ["host.docker.internal:host-gateway"],
            "volumes": volumes,
            "env_file": [str(profile_dir / "gateway.env")],
            # Depends on the pinned hermes-managed image layout (/opt/hermes/.venv/bin/python
            # and the /health HTTP endpoint on API_SERVER_PORT); if either path changes,
            # `docker compose up --wait` hangs until timeout. Verify a container boot before
            # bumping the pinned Hermes image.
            "healthcheck": {
                "test": [
                    "CMD",
                    "/opt/hermes/.venv/bin/python",
                    "-c",
                    (
                        "from urllib.request import urlopen; "
                        f"urlopen('http://127.0.0.1:{profile.port}/health', timeout=2).close()"
                    ),
                ],
                "interval": "5s",
                "timeout": "4s",
                "retries": 12,
                "start_period": "120s",
            },
            "restart": "unless-stopped",
        }
        if profile.env_file is not None:
            svc["env_file"].append(str(profile.env_file))
        services[f"hermes-{profile.id}"] = svc
    return {"services": services}


def render_all(
    config: HostConfig,
    *,
    systemd_dir: Path | None = None,
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    """Materialize Compose files, 0600 secret files, Hermes profiles, and units."""
    images = pinned_images(repo_root)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(config.state_dir, 0o700)

    paperclip_dir = config.state_dir / "paperclip"
    paperclip_dir.mkdir(parents=True, exist_ok=True)
    db_password = secrets.token_urlsafe(24)
    auth_secret = secrets.token_urlsafe(32)
    _write_private_once(
        paperclip_dir / ".env",
        f"BETTER_AUTH_SECRET={auth_secret}\n"
        f"PAPERCLIP_DB_PASSWORD={db_password}\n"
        f"PAPERCLIP_DATABASE_URL=postgresql://paperclip:{db_password}@db:5432/paperclip\n",
    )
    compose_path = paperclip_dir / "compose.yaml"
    compose_path.write_text(
        yaml.safe_dump(paperclip_compose(config, images), sort_keys=False),
        encoding="utf-8",
    )

    skills_root: Path | None = None
    skills_dir: str | None = None
    if config.hermes.include_campo_rules:
        skills_root = write_host_skills(config.state_dir / "skills")
        skills_dir = (
            str(skills_root)
            if config.hermes.runtime == "host"
            else CONTAINER_SKILLS_DIR
        )

    hermes_root = config.state_dir / "hermes"
    hermes_root.mkdir(parents=True, exist_ok=True)
    units: list[str] = []
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    default_unit_dir = (
        Path(xdg_config) / "systemd" / "user"
        if xdg_config
        else Path.home() / ".config" / "systemd" / "user"
    )
    unit_dir = systemd_dir or default_unit_dir
    for profile in config.hermes.profiles:
        pdir = hermes_root / profile.id
        pdir.mkdir(parents=True, exist_ok=True)
        os.chmod(pdir, 0o700)
        gateway_env = pdir / "gateway.env"
        _write_private_once(
            gateway_env,
            f"API_SERVER_KEY={secrets.token_urlsafe(32)}\n",
        )
        (pdir / "config.yaml").write_text(
            yaml.safe_dump(
                hermes_profile_config(profile, skills_dir=skills_dir), sort_keys=False
            ),
            encoding="utf-8",
        )
        soul = compose_soul(
            profile, include_campo_rules=config.hermes.include_campo_rules
        )
        if soul:
            (pdir / "SOUL.md").write_text(soul, encoding="utf-8")
        if config.hermes.runtime == "host":
            unit_dir.mkdir(parents=True, exist_ok=True)
            unit_name = systemd_unit_name(config.name, profile.id)
            (unit_dir / unit_name).write_text(
                hermes_systemd_unit(config, profile, pdir, gateway_env),
                encoding="utf-8",
            )
            units.append(unit_name)

    hermes_compose_path: Path | None = None
    if config.hermes.runtime == "container":
        hermes_compose_path = hermes_root / "compose.yaml"
        hermes_compose_path.write_text(
            yaml.safe_dump(
                hermes_container_compose(
                    config, images, hermes_root, skills_root=skills_root
                ),
                sort_keys=False,
            ),
            encoding="utf-8",
        )

    delivery_units: list[str] = []
    if config.delivery.enabled:
        unit_dir.mkdir(parents=True, exist_ok=True)
        svc_name = delivery_service_name(config.name)
        tmr_name = delivery_timer_name(config.name)
        (unit_dir / svc_name).write_text(
            delivery_service_unit(config, repo_root), encoding="utf-8"
        )
        (unit_dir / tmr_name).write_text(delivery_timer_unit(config), encoding="utf-8")
        delivery_units.extend([svc_name, tmr_name])

    return {
        "state_dir": str(config.state_dir),
        "paperclip_compose": str(compose_path),
        "hermes_runtime": config.hermes.runtime,
        "hermes_compose": str(hermes_compose_path) if hermes_compose_path else None,
        "skills_dir": str(skills_root) if skills_root else None,
        "systemd_units": units,
        "delivery_units": delivery_units,
        "images": images,
    }
