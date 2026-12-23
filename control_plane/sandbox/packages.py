"""Sandbox registry settings and the native client environment."""

import json
import re
import ssl
from pathlib import Path
from typing import Any

from control_plane.common.model_routes import HOST as MODEL_HOST
from control_plane.sandbox import settings

CERTIFICATES = re.compile(
    r"(?:\s*-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----)+\s*"
)
TARGET = "/run/campo-packages"
# Three days matches the standard supply-chain cooldown: most compromised PyPI/npm
# releases are detected and yanked within 24-72 hours, while legitimate security patches
# remain reachable within the same week. Before changing this default, verify pip/uv/npm
# resolution with `tests/test_sandbox_packages.py` and `tests/test_sandbox_internet_access.py`.
DEFAULT_SAFETY_AGE_DAYS = 3
SYSTEM_CA_BUNDLE = Path("/etc/ssl/certs/ca-certificates.crt")
ENV_KEYS = {
    "PIP_INDEX_URL",
    "PIP_CERT",
    "PIP_UPLOADED_PRIOR_TO",
    "UV_DEFAULT_INDEX",
    "UV_EXCLUDE_NEWER",
    "SSL_CERT_FILE",
    "NODE_EXTRA_CA_CERTS",
    "npm_config_registry",
    "npm_config_cafile",
    "npm_config_min_release_age",
    "npm_config_ignore_scripts",
    "npm_config_audit",
    "npm_config_omit_lockfile_registry_resolved",
    "pnpm_config_minimum_release_age",
    "pnpm_config_ignore_scripts",
}


def request(config: dict[str, Any] | None) -> dict[str, Any] | None:
    if config is None:
        return None
    data = config.copy()
    path = Path(data.pop("ca_file"))
    with path.open() as stream:
        ca = stream.read(65537)
    if len(ca) > 65536 or not CERTIFICATES.fullmatch(ca):
        raise ValueError("packages.ca_file must contain PEM certificates only.")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=ca)
    return data | {"ca": ca}


def saved(private: Path) -> dict[str, Any]:
    path = private / "packages.json"
    if not path.is_file():
        return {}
    result: dict[str, Any] = json.loads(path.read_text())
    return result


def configure(private: Path, config: dict[str, Any] | None) -> bool:
    desired = config or {}
    changed = saved(private) != desired
    if config:
        client = private / "packages"
        client.mkdir(mode=0o755, exist_ok=True)
        client.chmod(0o755)
        certificates = [
            SYSTEM_CA_BUNDLE.read_text(),
            config["ca"],
        ]
        zulip = private / "zulip.crt"
        if zulip.is_file():
            certificates.append(zulip.read_text())
        output = client / "ca.pem"
        bundle = "\n".join(certificates)
        if not output.is_file() or output.read_text() != bundle:
            temporary = output.with_suffix(".tmp")
            temporary.write_text(bundle)
            temporary.chmod(0o644)
            temporary.replace(output)
            changed = True
    if changed:
        settings.atomic_json(private / "packages.json", desired)
    return changed


def safety_environment(age: int) -> dict[str, str]:
    """Release-delay and install-script defaults for clients that reach a registry.

    These are defaults an agent can change, not enforcement. Python source packages
    still run their own build code when installed.
    """
    env = {
        "npm_config_ignore_scripts": "true",
        "pnpm_config_ignore_scripts": "true",
    }
    if age:
        env.update(
            {
                "UV_EXCLUDE_NEWER": f"P{age}D",
                "PIP_UPLOADED_PRIOR_TO": f"P{age}D",
                "npm_config_min_release_age": str(age),
                "pnpm_config_minimum_release_age": str(age * 1440),
            }
        )
    return env


def client_environment(config: dict[str, Any]) -> dict[str, str]:
    host = f"https://{MODEL_HOST}:{config['port']}"
    py_index = host + config["pypi_path"]
    certificate = TARGET + "/ca.pem"
    return {
        "PIP_INDEX_URL": py_index,
        "PIP_CERT": certificate,
        "UV_DEFAULT_INDEX": py_index,
        "SSL_CERT_FILE": certificate,
        "NODE_EXTRA_CA_CERTS": certificate,
        "npm_config_registry": host + config["npm_path"],
        "npm_config_cafile": certificate,
        "npm_config_audit": "false",
        "npm_config_omit_lockfile_registry_resolved": "true",
    } | safety_environment(config["minimum_age_days"])


def update_overlay(
    path: Path,
    services: list[str],
    private: Path,
    *,
    safety_age: int | None = None,
) -> bool:
    data = json.loads(path.read_text())
    config = saved(private)
    # With no shared repository, internet access still gets the safety defaults.
    safety = safety_environment(safety_age) if safety_age is not None else {}
    mount = f"{private / 'packages'}:{TARGET}:ro"
    touched = False
    for name in services:
        service = data["services"].get(name)
        if service is None:
            continue
        original = service.copy()
        env = service.get("environment", {})
        volumes = service.get("volumes", [])
        if (
            mount not in volumes
            and not config
            and not safety
            and not ENV_KEYS & env.keys()
        ):
            continue
        service["environment"] = {k: v for k, v in env.items() if k not in ENV_KEYS}
        if trust := env.get("REQUESTS_CA_BUNDLE"):
            # Workers trust the sandbox Zulip through both names. The package bundle
            # replaces this one below and contains the same certificate. Without it,
            # a worker's Zulip adapter rejects the server.
            service["environment"]["SSL_CERT_FILE"] = trust
        service["volumes"] = [value for value in volumes if value != mount]
        if config:
            service["environment"].update(client_environment(config))
            service["volumes"].append(mount)
        else:
            service["environment"].update(safety)
        touched |= service != original
    if touched:
        settings.atomic_json(path, data)
    return touched
