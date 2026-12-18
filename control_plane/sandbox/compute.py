"""Render the optional private job queue in the sandbox's Paperclip project."""

import json
from pathlib import Path
from typing import Any

from control_plane.sandbox import settings, vault
from control_plane.sandbox.services import docker

# Immediately below the first worker UID; slots only allocate increasing UIDs.
UID = 11000
SERVICE = "jobs"
INIT = "jobs-init"
CHANNEL = "/run/campo-jobs"
STATE = "/var/lib/campo-jobs"
CONFIG = "/etc/campo-pueue.yml"
SOCKET = "jobs-channel"
IMAGE = "${HERMES_PROFILE_IMAGE:?Set the managed Hermes image}"
COMPONENT = "components/agent-runtime/hermes/jobs"


def parse(conf: dict[str, Any], cpus: int, *, managed: bool) -> dict[str, Any]:
    if "compute" not in conf:
        return {}
    value = settings.mapping(conf["compute"], {"queue", "cpu_limits"}, "compute")
    queue = value.get("queue", False)
    limits = value.get("cpu_limits", True)
    if type(queue) is not bool or type(limits) is not bool:
        raise ValueError("compute.queue and compute.cpu_limits must be true or false")
    if queue and (not managed or conf.get("internet_access")):
        raise ValueError(
            "compute.queue requires managed Hermes and private networking "
            "(remove internet_access: true, or use network_zones for public research)"
        )
    if queue and limits and cpus < 2:
        raise ValueError("compute.queue with CPU limits requires at least two VM CPUs")
    return {"compute": {"queue": queue, "cpu_limits": limits}}


def request(config: dict[str, Any]) -> dict[str, Any]:
    value = config.get("compute", {})
    if not value.get("queue"):
        return {}
    return {
        "compute": {
            "runner_cpus": config["vm"]["cpus"] - 1 if value["cpu_limits"] else None
        }
    }


def worker(service: dict[str, Any], runner: dict[str, Any], root: Path) -> None:
    if "cpus" in runner:
        service["cpus"] = 1
    # Only slots in the private namespace get the queue credentials.
    if service.get("network_mode") != "service:server":
        return
    service["entrypoint"] = ["/bin/sh", "/opt/campo-worker-jobs"]
    service["volumes"] += [
        f"{root / COMPONENT / 'worker.sh'}:/opt/campo-worker-jobs:ro",
        f"{SOCKET}:{CHANNEL}:ro",
        f"{root / COMPONENT / 'pueue.yml'}:{CONFIG}:ro",
    ]


def definitions(root: Path, quota: int | None, mounts: object) -> dict[str, Any]:
    files = root / COMPONENT
    runner: dict[str, Any] = {
        "image": IMAGE,
        "user": f"{UID}:{UID}",
        "init": True,
        "restart": "unless-stopped",
        "entrypoint": ["/opt/hermes/.venv/bin/python", "/opt/campo-jobs.py"],
        "environment": {"HOME": STATE, "UV_CACHE_DIR": f"{STATE}/uv"},
        "working_dir": STATE,
        "command": [],
        "networks": ["team-model"],
        "depends_on": {INIT: {"condition": "service_completed_successfully"}},
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "volumes": [
            f"jobs-state:{STATE}",
            f"{SOCKET}:{CHANNEL}",
            f"{files / 'runner.py'}:/opt/campo-jobs.py:ro",
            f"{files / 'pueue.yml'}:{CONFIG}:ro",
        ],
        "healthcheck": {
            "test": [
                "CMD-SHELL",
                f"test -f {CHANNEL}/ready && pueue -c {CONFIG} status --json >/dev/null",
            ],
            "interval": "41s",
            # start_interval requires Docker >= 25.0 and Compose >= 2.20.2 (guest pins
            # 29.10.0 / 5.8.0); older pins reject it or wait the 41s steady interval.
            "start_interval": "5s",
            "timeout": "2s",
            "retries": 3,
            "start_period": "60s",
        },
    }
    if quota is not None:
        runner["cpus"] = quota
    vault.bind_worker(runner, mounts)
    return {
        INIT: {
            "image": IMAGE,
            "user": "0:0",
            "network_mode": "none",
            "entrypoint": [
                "install",
                "-d",
                "-m",
                "0750",
                "-o",
                str(UID),
                "-g",
                str(UID),
                STATE,
                CHANNEL,
            ],
            "volumes": [f"jobs-state:{STATE}", f"{SOCKET}:{CHANNEL}"],
        },
        SERVICE: runner,
    }


def render(
    path: Path, root: Path, names: list[str], payload: dict[str, Any], mounts: object
) -> bool:
    enabled = "compute" in payload
    raw = json.loads(path.read_text())
    services = raw["services"]
    if not enabled and SERVICE not in services:
        return False
    was_enabled = SERVICE in services
    original = json.dumps(raw)
    for key in (SERVICE, INIT):
        services.pop(key, None)
    for name in names:
        slot = services[name]
        if was_enabled:
            slot.pop("cpus", None)
        if slot.get("entrypoint") == ["/bin/sh", "/opt/campo-worker-jobs"]:
            slot.pop("entrypoint")
            slot["volumes"] = [
                item
                for item in slot["volumes"]
                if not (
                    isinstance(item, str)
                    and item.endswith(
                        (
                            f":{CHANNEL}:ro",
                            ":/opt/campo-worker-jobs:ro",
                            f":{CONFIG}:ro",
                        )
                    )
                )
            ]
    volumes = raw["volumes"]
    if enabled:
        services.update(definitions(root, payload["compute"]["runner_cpus"], mounts))
        volumes.update({SOCKET: {}, "jobs-state": {}})
        for name in names:
            worker(services[name], services[SERVICE], root)
    else:
        for name in (SOCKET, "jobs-state"):
            volumes.pop(name, None)
    if json.dumps(raw) == original:
        return False
    settings.atomic_json(path, raw)
    return True


def remove() -> None:
    # Do not use --remove-orphans: that also removes unrelated sandbox services.
    for service in (SERVICE, INIT):
        ids = docker(
            "ps",
            "-aq",
            "--filter",
            "label=com.docker.compose.project=campo-sandbox-paperclip",
            "--filter",
            f"label=com.docker.compose.service={service}",
        ).splitlines()
        if ids:
            docker("rm", "-f", *ids)


def pending(private: Path) -> Path:
    return private / "jobs-update-pending"


def services(path: Path) -> list[str]:
    if path.is_file() and f'"{SERVICE}"' in path.read_text():
        # Both the private overlay and Ansible's copy use JSON.
        if SERVICE not in json.loads(path.read_text()).get("services", {}):
            return []
        return [INIT, SERVICE]
    return []


def active_services(private: Path) -> list[str]:
    return services(private / "paperclip.compose.json")


def render_for_install(
    root: Path,
    private: Path,
    state: Path,
    inventory: dict[str, Any],
    payload: dict[str, Any],
) -> None:
    if "compute" in payload:
        render_overlay(root, private, state, inventory, payload)


def render_overlay(
    root: Path,
    private: Path,
    state: Path,
    inventory: dict[str, Any],
    payload: dict[str, Any],
) -> bool:
    from control_plane.sandbox import team

    overlay = private / "paperclip.compose.json"
    return overlay.is_file() and render(
        overlay,
        root,
        team.workers(private),
        payload,
        vault.worker_paths(state, inventory),
    )


def reconcile(
    root: Path,
    private: Path,
    state: Path,
    inventory: dict[str, Any],
    payload: dict[str, Any],
) -> None:
    changed = render_overlay(root, private, state, inventory, payload)
    if changed:
        pending(private).touch(mode=0o600)


def stop_disabled(private: Path, state: Path, payload: dict[str, Any]) -> None:
    if "compute" not in payload and (
        active_services(private) or services(state / "paperclip/site.compose.yaml")
    ):
        pending(private).touch(mode=0o600)
        remove()
