"""Render and reconcile opt-in private MLflow experiment tracking."""

import base64
import configparser
import http.client
import json
import secrets
from pathlib import Path
from typing import Any

from control_plane.sandbox import settings, vault
from control_plane.sandbox.services import docker

SERVICE = "mlflow"
INIT = "mlflow-init"
DATA_DIR = "/data"
ARTIFACTS_DIR = "/data/artifacts"
AUTH_CONFIG_TARGET = "/run/private/auth.ini"
ENV_FILE_NAME = "mlflow.env"
AUTH_INI_NAME = "mlflow-auth.ini"
ADMIN_PASS_FILE = "mlflow-admin-password"  # noqa: S105 -- filename, not password
SECRET_KEY_FILE = "mlflow-secret-key"  # noqa: S105 -- filename, not secret
WORKERS_DIR = "mlflow-workers"
PORT = 5000
TRACKING_URI = f"http://{SERVICE}:{PORT}"
# Pinned MLflow 3.17.2 image digest from config/catalog/components.yml and Q0.
IMAGE = (
    "ghcr.io/mlflow/mlflow@"
    "sha256:2cc40b3208991940d824d04f339833a0b69507569012aa5ec545690608602fc0"
)
# Basic auth requires Flask-WTF==1.3.0 and WTForms==3.3.2 layered onto IMAGE via
# the shared components/experiments/mlflow/deploy/files/mlflow.Dockerfile.
DOCKERFILE_DIR = (
    Path(__file__).resolve().parents[2] / "components/experiments/mlflow/deploy/files"
)
BUILT_IMAGE = "campo-sandbox-mlflow:3.17.2"
UID = 10999
STATE_VOLUME = "mlflow-data"


def parse(conf: dict[str, Any], *, managed: bool) -> dict[str, Any]:
    if "experiments" not in conf:
        return {}
    value = settings.mapping(conf["experiments"], {"mlflow"}, "experiments")
    mlflow = value.get("mlflow", False)
    if type(mlflow) is not bool:
        raise ValueError("experiments.mlflow must be true or false")
    if mlflow and not managed:
        raise ValueError("experiments.mlflow requires managed Hermes")
    return {"experiments": {"mlflow": mlflow}}


def request(config: dict[str, Any]) -> dict[str, Any]:
    value = config.get("experiments", {})
    if not value.get("mlflow"):
        return {}
    return {"experiments": {"mlflow": True}}


def enabled_in_request(payload: dict[str, Any]) -> bool:
    return bool(payload.get("experiments", {}).get("mlflow"))


def pending(private: Path) -> Path:
    return private / "experiments-update-pending"


def services(path: Path) -> list[str]:
    if path.is_file() and f'"{SERVICE}"' in path.read_text():
        if SERVICE not in json.loads(path.read_text()).get("services", {}):
            return []
        return [INIT, SERVICE]
    return []


def active_services(private: Path) -> list[str]:
    return services(private / "paperclip.compose.json")


def admin_password(private: Path) -> str:
    path = private / ADMIN_PASS_FILE
    if path.is_file():
        return path.read_text().strip()
    value = secrets.token_urlsafe(24)
    settings.atomic_text(path, value + "\n")
    return value


def secret_key(private: Path) -> str:
    path = private / SECRET_KEY_FILE
    if path.is_file():
        return path.read_text().strip()
    value = secrets.token_hex(32)
    settings.atomic_text(path, value + "\n")
    return value


def worker_password(private: Path, worker: str) -> str:
    directory = private / WORKERS_DIR
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / f"{worker}.password"
    if path.is_file():
        return path.read_text().strip()
    value = secrets.token_urlsafe(24)
    settings.atomic_text(path, value + "\n")
    return value


def ensure_files(private: Path) -> tuple[Path, Path]:
    admin_pw = admin_password(private)
    flask_secret = secret_key(private)
    env_path = private / ENV_FILE_NAME
    settings.atomic_text(
        env_path,
        f"MLFLOW_FLASK_SERVER_SECRET_KEY={flask_secret}\n",
    )
    parser = configparser.ConfigParser()
    # Private-zone workers on campo-team collaborate on shared sandbox experiments
    # and must be able to create experiments and log runs/metrics without admin
    # user-management rights; EDIT grants read+write on experiments while READ
    # would block workers from logging to shared experiments. Research-zone
    # workers receive neither credentials nor network access to MLflow.
    parser["mlflow"] = {
        "default_permission": "EDIT",
        "database_uri": f"sqlite:////{DATA_DIR.lstrip('/')}/auth.db",
        "admin_username": "admin",
        "admin_password": admin_pw,
    }
    ini_path = private / AUTH_INI_NAME
    from io import StringIO

    buf = StringIO()
    parser.write(buf)
    settings.atomic_text(ini_path, buf.getvalue())
    return env_path, ini_path


def definitions(private: Path) -> dict[str, Any]:
    env_path, ini_path = ensure_files(private)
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
                DATA_DIR,
                ARTIFACTS_DIR,
            ],
            "volumes": [f"{STATE_VOLUME}:{DATA_DIR}"],
        },
        SERVICE: {
            "image": BUILT_IMAGE,
            "build": {
                "context": str(DOCKERFILE_DIR),
                "dockerfile": "mlflow.Dockerfile",
            },
            "user": f"{UID}:{UID}",
            "restart": "unless-stopped",
            "command": [
                "mlflow",
                "server",
                "--app-name",
                "basic-auth",
                "--host",
                "0.0.0.0",  # noqa: S104 -- private bridge container only
                "--port",
                str(PORT),
                # MLflow 3.17.2 rejects non-loopback Host headers with 403 unless allowlisted.
                "--allowed-hosts",
                f"{SERVICE}:{PORT},{SERVICE},127.0.0.1:{PORT},localhost:{PORT}",
                "--backend-store-uri",
                f"sqlite:////{DATA_DIR.lstrip('/')}/mlflow.db",
                "--artifacts-destination",
                ARTIFACTS_DIR,
            ],
            "env_file": [str(env_path)],
            "environment": {
                "MLFLOW_AUTH_CONFIG_PATH": AUTH_CONFIG_TARGET,
            },
            "networks": ["team-model"],
            "depends_on": {INIT: {"condition": "service_completed_successfully"}},
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "volumes": [
                f"{STATE_VOLUME}:{DATA_DIR}",
                f"{ini_path}:{AUTH_CONFIG_TARGET}:ro",
            ],
            "healthcheck": {
                "test": [
                    "CMD",
                    "python",
                    "-c",
                    "import urllib.request; "
                    f'urllib.request.urlopen("http://127.0.0.1:{PORT}/health")',
                ],
                "interval": "47s",
                # start_interval requires Docker >= 25.0 and Compose >= 2.20.2 (guest pins
                # 29.10.0 / 5.8.0); older pins reject it or wait the 47s steady interval.
                "start_interval": "5s",
                "timeout": "3s",
                "retries": 3,
                "start_period": "60s",
            },
        },
    }


def worker_env(private: Path, worker: str) -> dict[str, str]:
    return {
        "MLFLOW_TRACKING_URI": TRACKING_URI,
        "MLFLOW_TRACKING_USERNAME": worker,
        "MLFLOW_TRACKING_PASSWORD": worker_password(private, worker),
    }


def clear_worker(service: dict[str, Any]) -> None:
    env = service.get("environment")
    if isinstance(env, dict):
        for key in (
            "MLFLOW_TRACKING_URI",
            "MLFLOW_TRACKING_USERNAME",
            "MLFLOW_TRACKING_PASSWORD",
        ):
            env.pop(key, None)


def apply_worker(service: dict[str, Any], private: Path, name: str) -> None:
    clear_worker(service)
    zone = service.get("labels", {}).get(vault.ZONE_LABEL, "private")
    if zone == "research" or service.get("network_mode") != "service:server":
        return
    service.setdefault("environment", {}).update(worker_env(private, name))


def render(
    path: Path, private: Path, names: list[str], payload: dict[str, Any]
) -> bool:
    enabled = enabled_in_request(payload)
    raw = json.loads(path.read_text())
    services_map = raw["services"]
    if not enabled and SERVICE not in services_map:
        return False
    original = json.dumps(raw)
    for key in (SERVICE, INIT):
        services_map.pop(key, None)
    for name in names:
        clear_worker(services_map[name])
    volumes = raw["volumes"]
    if enabled:
        services_map.update(definitions(private))
        volumes[STATE_VOLUME] = {}
        for name in names:
            apply_worker(services_map[name], private, name)
    else:
        volumes.pop(STATE_VOLUME, None)
    if json.dumps(raw) == original:
        return False
    settings.atomic_json(path, raw)
    return True


def remove() -> None:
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


def render_for_install(
    private: Path,
    payload: dict[str, Any],
) -> None:
    if enabled_in_request(payload):
        render_overlay(private, payload)


def render_overlay(private: Path, payload: dict[str, Any]) -> bool:
    from control_plane.sandbox import team

    overlay = private / "paperclip.compose.json"
    return overlay.is_file() and render(
        overlay,
        private,
        team.workers(private),
        payload,
    )


def reconcile(private: Path, payload: dict[str, Any]) -> None:
    if render_overlay(private, payload):
        pending(private).touch(mode=0o600)


def stop_disabled(private: Path, state: Path, payload: dict[str, Any]) -> None:
    if not enabled_in_request(payload) and (
        active_services(private) or services(state / "paperclip/site.compose.yaml")
    ):
        pending(private).touch(mode=0o600)
        remove()


def _create_user_via_http(
    host: str, port: int, admin_pw: str, username: str, password: str
) -> None:
    creds = base64.b64encode(f"admin:{admin_pw}".encode()).decode()
    conn = http.client.HTTPConnection(host, port, timeout=10)
    try:
        conn.request(
            "POST",
            "/api/2.0/mlflow/users/create",
            body=json.dumps({"username": username, "password": password}),
            headers={
                "Authorization": f"Basic {creds}",
                "Content-Type": "application/json",
            },
        )
        resp = conn.getresponse()
        body = resp.read().decode(errors="replace")
        if resp.status in (200, 201):
            return
        if resp.status == 400 and "already exists" in body.lower():
            return
        raise RuntimeError(f"MLflow create_user returned HTTP {resp.status}: {body}")
    finally:
        conn.close()


def ensure_worker_users(private: Path) -> None:
    """Create MLflow basic-auth users for private-zone workers via the REST API."""
    if not active_services(private):
        return
    overlay = json.loads((private / "paperclip.compose.json").read_text())
    admin_pw = admin_password(private)
    for name, service in overlay.get("services", {}).items():
        if not name.startswith("slot-") or name.endswith(("-store", "-dashboard")):
            continue
        zone = service.get("labels", {}).get(vault.ZONE_LABEL, "private")
        if zone == "research" or service.get("network_mode") != "service:server":
            continue
        pw = worker_password(private, name)
        script = (
            "import base64, http.client, json, sys; "
            "u, p, admin_pw = sys.argv[1:4]; "
            "creds = base64.b64encode(f'admin:{admin_pw}'.encode()).decode(); "
            f"c = http.client.HTTPConnection('127.0.0.1', {PORT}, timeout=10); "
            "c.request('POST', '/api/2.0/mlflow/users/create', "
            "body=json.dumps({'username': u, 'password': p}), "
            "headers={'Authorization': f'Basic {creds}', "
            "'Content-Type': 'application/json'}); "
            "r = c.getresponse(); b = r.read().decode(errors='replace'); "
            "assert r.status in (200, 201) or "
            "(r.status == 400 and 'already exists' in b.lower()), (r.status, b)"
        )
        from control_plane.sandbox.services import container

        target = container("paperclip", SERVICE)
        docker("exec", target, "python", "-c", script, name, pw, admin_pw, timeout=15)


def apply_and_provision(private: Path, state: Path, payload: dict[str, Any]) -> bool:
    """Stop disabled MLflow, reconcile overlay, and return whether a change is pending."""
    stop_disabled(private, state, payload)
    reconcile(private, payload)
    return pending(private).exists()


def finish_apply(private: Path) -> None:
    """Clear pending marker and provision per-worker MLflow accounts."""
    pending(private).unlink(missing_ok=True)
    ensure_worker_users(private)
