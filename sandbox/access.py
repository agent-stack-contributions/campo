"""Publish the sandbox's browser routes through a trusted host Caddy instance."""

import fcntl
import json
import shutil
import socket
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import urlsplit

SERVICES = {"paperclip": "Paperclip", "zulip": "Zulip", "forgejo": "Forgejo"}


def urls(name: str, config: dict[str, Any] | None) -> dict[str, str]:
    if not config:
        return {}
    origin = f"{name}.{config['domain']}"
    port = "" if config["port"] == 443 else f":{config['port']}"
    return {"home": f"https://open-{origin}{port}"} | {
        service: f"https://{service}-{origin}{port}" for service in SERVICES
    }


def render(
    name: str, links: dict[str, str], ports: dict[str, int], zulip_ca: Path
) -> str:
    items = "".join(
        f'<li><a href="{links[service]}">{label}</a></li>'
        for service, label in SERVICES.items()
    )
    page = (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width">'
        f"<title>Campo · {name}</title><h1>{name}</h1><ul>{items}</ul></html>"
    )
    sites = [
        f"{links['home']} {{\n"
        "  import campo_browser\n"
        '  header Content-Type "text/html; charset=utf-8"\n'
        "  header Content-Security-Policy \"default-src 'none'; frame-ancestors 'none'\"\n"
        f"  respond / {json.dumps(page, ensure_ascii=False)}\n"
        "  respond 404\n}"
    ]
    for service in SERVICES:
        target = f"127.0.0.1:{ports[service]}"
        if service == "zulip":
            host = urlsplit(links["zulip"]).hostname
            proxy = (
                f"reverse_proxy https://{target} {{\n"
                "    header_up Host {http.request.hostport}\n"
                "    transport http {\n"
                f"      tls_server_name {host}\n"
                f"      tls_trust_pool file {json.dumps(str(zulip_ca))}\n"
                "    }\n  }"
            )
        else:
            proxy = f"reverse_proxy {target}"
        sites.append(f"{links[service]} {{\n  import campo_browser\n  {proxy}\n}}")
    return "\n\n".join(sites) + "\n"


def directory(config: dict[str, Any]) -> Path:
    root = Path(config["caddy_directory"])
    socket = root / "admin.sock"
    if (
        not (root / "Caddyfile").is_file()
        or not (root / "sites").is_dir()
        or not socket.is_socket()
        or root.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO)
        or not shutil.which("caddy")
    ):
        raise RuntimeError(
            "Start Caddy with the Campo browser example in a private directory "
            "(chmod 700), and put its CLI on PATH."
        )
    return root


def write(path: Path, contents: str | None) -> None:
    if contents is None:
        path.unlink(missing_ok=True)
        return
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        handle.write(contents)
        tmp = Path(handle.name)
    tmp.replace(path)


def admin_available(root: Path) -> bool:
    with socket.socket(socket.AF_UNIX) as admin:
        admin.settimeout(1)
        try:
            admin.connect(str(root / "admin.sock"))
        except (FileNotFoundError, ConnectionRefusedError):
            return False
    return True


def unpublish_offline(fragment: Path, ca: Path) -> None:
    fragment.unlink(missing_ok=True)
    ca.unlink(missing_ok=True)
    print(
        "Removed the saved browser routes. If Caddy is still running, "
        "restart it to clear its live routes before starting another sandbox.",
        file=sys.stderr,
    )


def sync(
    name: str,
    config: dict[str, Any] | None,
    instance: str,
    ports: dict[str, int],
    certificate: str | None = None,
) -> None:
    if not config:
        return
    root = Path(config["caddy_directory"])
    sites = root / "sites"
    fragment = sites / f"campo-{name}.caddy"
    ca = sites / f"campo-{name}.crt"
    if certificate is None and not fragment.exists():
        return
    owner = f"# Campo sandbox {instance}\n"
    with (root / "routes.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        before = fragment.read_text() if fragment.is_file() else None
        if before is not None and not before.startswith(owner):
            raise RuntimeError(
                f"The Caddy route for {name} belongs to another sandbox."
            )
        if certificate is None and not admin_available(root):
            unpublish_offline(fragment, ca)
            return
        directory(config)
        prior_cert = ca.read_text() if ca.is_file() else None
        after = (
            owner + render(name, urls(name, config), ports, ca)
            if certificate is not None
            else None
        )
        if before == after and prior_cert == certificate:
            return
        try:
            if certificate is not None:
                write(ca, certificate)
            write(fragment, after)
            subprocess.run(  # noqa: S603 -- operator-owned Caddy config, no shell
                [  # noqa: S607 -- host Caddy CLI
                    "caddy",
                    "reload",
                    "--config",
                    str(root / "Caddyfile"),
                    "--address",
                    f"unix/{root / 'admin.sock'}",
                ],
                check=True,
                timeout=20,
            )
        except (OSError, subprocess.SubprocessError) as error:
            write(fragment, before)
            write(ca, prior_cert)
            raise RuntimeError(f"Could not reload Caddy for sandbox {name}.") from error
        if certificate is None:
            ca.unlink(missing_ok=True)
