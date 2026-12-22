"""Write the sandbox service inventory and run its deployment playbooks."""

import json
import os
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlsplit

from control_plane.sandbox import install_time, vault
from control_plane.sandbox.release import PACKAGE_DIR, ROOT
from control_plane.sandbox.services import CHAT, FORGEJO_HEALTH_PATH, STACK
from control_plane.sandbox.settings import atomic_json, atomic_text, read_private

ZULIP_SECRETS = (
    "postgres_password",
    "memcached_password",
    "rabbitmq_password",
    "redis_password",
    "secret_key",
    "email_password",
)


def config(
    ports: dict[str, int],
    browser_urls: dict[str, str] | None = None,
    *,
    external_vault: bool = False,
    files: Iterable[str] = (),
) -> dict[str, Any]:
    from control_plane.sandbox import install

    browser_urls = browser_urls or {}
    origin = f"http://127.0.0.1:{ports['paperclip']}"
    chat_authority = (
        urlsplit(browser_urls["zulip"]).netloc
        if browser_urls
        else f"{CHAT}:{ports['zulip']}"
    )
    chat_host = chat_authority.partition(":")[0]
    chat = f"https://{chat_host}:{ports['zulip']}"
    git = f"http://127.0.0.1:{ports['forgejo']}"
    service_wait = install_time.current().service
    components = {
        "paperclip": {
            "endpoint": origin,
            "health_url": origin + "/api/health",
            "port": ports["paperclip"],
            "gateway_network": install.NETWORK,
            "start_timeout": service_wait,
            "ca_bundle_file": str(install.PRIVATE / "hermes.crt"),
        },
        "zulip": {
            "endpoint": chat,
            "hostname": chat_authority,
            "administrator": install.EMAIL,
            "port": ports["zulip"],
            "email_host": "disabled.invalid",
            "gateway_network": install.NETWORK,
            "start_timeout": service_wait,
        },
        "forgejo": {
            "endpoint": git,
            "port": ports["forgejo"],
            "health_url": git + FORGEJO_HEALTH_PATH,
        },
    }
    for name in ("paperclip", "forgejo"):
        if name in browser_urls:
            components[name]["browser_endpoint"] = browser_urls[name]
    for component in components.values():
        component.update(mode="managed", installation="new")
    inventory: dict[str, Any] = {
        "ansible_connection": "local",
        "ansible_python_interpreter": sys.executable,
        "stack_id": STACK,
        "stack_root": str(install.STATE),
        "stack_components": components,
        "stack_sensitive": {
            "paperclip": {
                "env_file": str(install.PRIVATE / "paperclip.env"),
                "compose_overlay": str(install.PRIVATE / "paperclip.compose.json"),
            },
            "zulip": {"secret_directory": str(install.PRIVATE / "zulip")},
            "forgejo": {"env_file": str(install.PRIVATE / "forgejo.env")},
        },
    }
    vault.set_inventory(inventory, external_vault, files)
    return inventory


def prepare_dispatch(*, with_agent: bool = True, proxy: str | None = None) -> None:
    from control_plane.sandbox import install

    pem = install.PRIVATE / "hermes.pem"
    cert = install.PRIVATE / "hermes.crt"
    if with_agent:
        prepare_dispatch_tls(pem, cert)

    services: dict[str, Any] = {
        "db": {"restart": "unless-stopped"},
        "server": {
            "restart": "unless-stopped",
            "environment": {
                "PAPERCLIP_TELEMETRY_DISABLED": "1",
                "PAPERCLIP_DB_MIGRATE": "1",
                # Paperclip keeps every dump for a week by default. Hourly dumps
                # left too little space for upgrades, so take two per day instead.
                # Re-test with pytest tests/test_sandbox.py::test_sandbox_spaces_paperclip_backups_twelve_hours_apart
                "PAPERCLIP_DB_BACKUP_INTERVAL_MINUTES": "720",
            },
        },
    }
    if with_agent:
        python = install.HOME / "venv/bin/python"
        image = (
            proxy
            or install.run(
                str(python),
                "-c",
                "import yaml; print(yaml.safe_load(open('components/orchestration/paperclip/reporting/compose.yml'))"
                "['services']['reporting']['image'])",
                capture=True,
            ).strip()
        )
        services["hermes-dispatch"] = {
            "image": image,
            # The dispatch proxy shares Paperclip's Compose project and routes
            # Paperclip's Hermes callbacks, so wait until Paperclip server is healthy.
            "depends_on": {"server": {"condition": "service_healthy"}},
            "healthcheck": {
                # The pinned Alpine HAProxy image omits bash; wget checks the
                # 127.0.0.1:8444 -> 8443 TLS loopback health frontend for HTTP 200.
                "test": [
                    "CMD",
                    "wget",
                    "-q",
                    "-O",
                    "/dev/null",
                    "http://127.0.0.1:8444/",
                ],
                "interval": "37s",
                # start_interval requires Docker >= 25.0 and Compose >= 2.20.2 (guest pins
                # 29.10.0 / 5.8.0); older pins reject it or wait the 37s steady interval.
                "start_interval": "2s",
                "timeout": "4s",
                "retries": 3,
                "start_period": "30s",
            },
            "read_only": True,
            "user": "1000:1000",
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "networks": {"gateways": {"aliases": ["campo-hermes"]}},
            "volumes": [
                f"{install.ROOT}/{PACKAGE_DIR}/dispatch.cfg:/usr/local/etc/haproxy/haproxy.cfg:ro",
                f"{pem}:/run/hermes.pem:ro",
                f"{cert}:/run/hermes.crt:ro",
            ],
            "restart": "unless-stopped",
        }
    (install.PRIVATE / "paperclip.compose.json").write_text(
        json.dumps({"services": services})
    )


def prepare_dispatch_tls(pem: Path, cert: Path) -> None:
    from control_plane.sandbox import install

    combined = read_private(pem)
    if combined is None:
        with TemporaryDirectory(dir=pem.parent) as staging:
            key = Path(staging) / "hermes.key"
            certificate = Path(staging) / "hermes.crt"
            install.run(
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-noenc",
                "-days",
                "365",
                "-subj",
                "/CN=campo-hermes",
                "-addext",
                "subjectAltName=DNS:campo-hermes",
                "-keyout",
                str(key),
                "-out",
                str(certificate),
                capture=True,
            )
            combined = certificate.read_text() + key.read_text()
            atomic_text(pem, combined)
    # The bundle is the source of truth if a write is interrupted before the
    # separate CA certificate is published.
    body, end, _ = combined.partition("-----END CERTIFICATE-----")
    if not end:
        raise RuntimeError("The Hermes dispatch bundle has no certificate.")
    public = body + end
    if read_private(cert) != public:
        atomic_text(cert, public + "\n")


def prepare_files() -> None:
    from control_plane.sandbox import install

    password = install.token("database-password")
    atomic_text(
        install.PRIVATE / "paperclip.env",
        f"BETTER_AUTH_SECRET={install.token('paperclip-auth')}\nPAPERCLIP_DB_PASSWORD={password}\n"
        f"PAPERCLIP_DATABASE_URL=postgresql://paperclip:{password}@db:5432/paperclip\n",
    )
    atomic_text(
        install.PRIVATE / "forgejo.env",
        "FORGEJO__database__DB_TYPE=sqlite3\nFORGEJO__security__INSTALL_LOCK=true\n",
    )
    (install.PRIVATE / "zulip").mkdir(exist_ok=True)
    for name in ZULIP_SECRETS:
        install.token("zulip/" + name)


def save_inventory(variables: dict[str, Any], path: Path) -> None:
    atomic_json(
        path,
        {"all": {"children": {"agent_stack": {"hosts": {"localhost": variables}}}}},
    )


def read_inventory(path: Path) -> dict[str, Any]:
    saved = json.loads(path.read_text())
    return dict(saved["all"]["children"]["agent_stack"]["hosts"]["localhost"])


def play(
    variables: dict[str, Any],
    recipe: str = "deploy",
    *,
    root: Path = ROOT,
    tools: Path | None = None,
    inventory: Path | None = None,
) -> None:
    from control_plane.sandbox import install

    inventory = inventory or install.PRIVATE / "inventory.json"
    tools = tools or install.HOME
    for name in ("paperclip", "zulip", "hermes"):
        if (
            name in variables["stack_components"]
            and (install.STATE / name / "release.json").is_file()
        ):
            # The shared recipe validates the exact previously fetched commit.
            variables["stack_components"][name]["offline"] = True
    install.save_inventory(variables, inventory)
    venv = tools / "venv/bin"
    # Execute the target's recipes and ansible.cfg, including when restoring an older release.
    install.RECIPE_LOG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    install.RECIPE_LOG.unlink(missing_ok=True)
    environment = os.environ | {
        "ANSIBLE_COLLECTIONS_PATH": str(tools / "collections"),
        "ANSIBLE_LOG_PATH": str(install.RECIPE_LOG),
    }
    # Shared orchestration playbooks pass a bare name (resolved under deploy/playbooks/);
    # component-owned playbooks pass a repo-relative path containing '/' (e.g.
    # components/governance/board/deploy/board-governance.yml). `recipe` must remain a
    # trusted code literal (never operator- or PR-influenced input); audit all
    # `install.play()` callers before changing the '/' discriminator.
    playbook = recipe if "/" in recipe else f"deploy/playbooks/{recipe}.yml"
    subprocess.run(  # noqa: S603 -- fixed executable and reviewed local inventory
        [
            str(venv / "ansible-playbook"),
            "-i",
            str(inventory),
            playbook,
        ],
        cwd=root,
        env=environment,
        check=True,
        timeout=install_time.current().total,
    )


def endpoints(inventory: dict[str, Any]) -> dict[str, str]:
    return {
        name: values["endpoint"]
        for name, values in inventory["stack_components"].items()
    }
