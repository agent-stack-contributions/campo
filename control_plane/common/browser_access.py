"""Shared private-browser route parsing and Caddy route transactions.

Sandboxes and connected hosts use the same generator, but keep different route
files and owners. This module is deliberately a leaf: it must not import the
host or sandbox packages.
"""

import fcntl
import ipaddress
import json
import re
import shutil
import socket
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import urlsplit

from control_plane.common.yaml_io import file_ref, integer, mapping

SERVICES = {"paperclip": "Paperclip", "zulip": "Zulip", "forgejo": "Forgejo"}
HOST_SERVICES = {"paperclip": "Paperclip"}


def browser_access(value: object, directory: Path) -> dict[str, Any]:
    """Parse the access block shared by sandbox and connected-host settings."""
    config = mapping(value, {"domain", "port", "caddy_directory"}, "access")
    domain = config.get("domain")
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if (
        not isinstance(domain, str)
        or len(domain) > 189
        or not re.fullmatch(rf"{label}(?:\.{label})+", domain)
    ):
        raise ValueError("access.domain must be a DNS suffix in lowercase")
    port = config.get("port", 443)
    integer(port, 1, 65535, "access.port")
    return {
        "domain": domain,
        "port": port,
        "caddy_directory": file_ref(
            config.get("caddy_directory"), directory, "access.caddy_directory"
        ),
    }


def urls(
    name: str,
    config: dict[str, Any] | None,
    services: dict[str, str] | None = None,
) -> dict[str, str]:
    if not config:
        return {}
    selected = SERVICES if services is None else services
    origin = f"{name}.{config['domain']}"
    port = "" if config["port"] == 443 else f":{config['port']}"
    return {"home": f"https://open-{origin}{port}"} | {
        service: f"https://{service}-{origin}{port}" for service in selected
    }


def render(
    name: str,
    links: dict[str, str],
    ports: dict[str, int],
    zulip_ca: Path | None,
    services: dict[str, str] | None = None,
) -> str:
    """Render the landing page and selected application routes.

    The default service set and formatting are unchanged for sandbox callers.
    A connected host selects only Paperclip and therefore needs no Zulip CA.
    """
    selected = SERVICES if services is None else services
    items = "".join(
        f'<li><a href="{links[service]}">{label}</a></li>'
        for service, label in selected.items()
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
    for service in selected:
        target = f"127.0.0.1:{ports[service]}"
        if service == "zulip":
            if zulip_ca is None:
                raise ValueError("Zulip browser routes require a CA certificate")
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
    socket_path = root / "admin.sock"
    if (
        not (root / "Caddyfile").is_file()
        or not (root / "sites").is_dir()
        or not socket_path.is_socket()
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
        except OSError:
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


def _hostname(address: str) -> str | None:
    address = address.split("#", 1)[0].strip()
    if not address or address.startswith(("#", "import ", "reverse_proxy ")):
        return None
    try:
        parsed = urlsplit(address if "://" in address else f"//{address}")
        host = parsed.hostname
        if not host:
            return None
    except ValueError:
        return None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return None
    host = host.rstrip(".").casefold()
    return host if "." in host else None


def hostnames(contents: str) -> set[str]:
    """Read site addresses from a Caddyfile without evaluating its directives."""
    found: set[str] = set()
    for line in contents.splitlines():
        header = line.split("{", 1)[0].strip()
        if not header or header.startswith("#"):
            continue
        for address in header.split(","):
            host = _hostname(address)
            if host:
                found.add(host)
    return found


def check_collisions(root: Path, fragment: Path, links: dict[str, str]) -> None:
    """Refuse a hostname owned by another file, including hand-written sites."""
    wanted = {
        urlsplit(url).hostname
        for url in links.values()
        if urlsplit(url).hostname is not None
    }
    sites = root / "sites"
    if not sites.is_dir():
        return
    for path in sorted(sites.glob("*.caddy")):
        if path.resolve() == fragment.resolve():
            continue
        try:
            used = hostnames(path.read_text(encoding="utf-8")).intersection(wanted)
        except OSError as error:
            raise RuntimeError(f"Could not inspect Caddy routes in {path}.") from error
        if used:
            host = sorted(used)[0]
            raise RuntimeError(
                f"Caddy hostname {host} is already used by {path}. "
                "Move or remove that route before applying this host or sandbox."
            )


def _reload(root: Path, run: Callable[..., Any]) -> None:
    run(
        [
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


def publish(  # noqa: PLR0913 -- route transaction needs explicit dependencies
    name: str,
    config: dict[str, Any],
    owner: str,
    ports: dict[str, int],
    *,
    certificate: str | None = None,
    fragment_name: str | None = None,
    services: dict[str, str] | None = None,
    zulip_ca: Path | None = None,
    directory_fn: Callable[[dict[str, Any]], Path] | None = None,
    run: Callable[..., Any] | None = None,
    write_fn: Callable[[Path, str | None], None] | None = None,
) -> None:
    """Publish routes and roll back both files if Caddy rejects the reload."""
    selected = SERVICES if services is None else services
    if certificate is None and "zulip" in selected:
        raise ValueError("Zulip browser publishing requires a certificate; use remove")
    root = Path(config["caddy_directory"])
    sites = root / "sites"
    selected_fragment = fragment_name or f"campo-{name}.caddy"
    if Path(selected_fragment).name != selected_fragment or selected_fragment in {
        "",
        ".",
        "..",
    }:
        raise ValueError("Caddy fragment name must be a plain file name")
    fragment = sites / selected_fragment
    ca = sites / f"{fragment.stem}.crt"
    check_directory = directory_fn or directory
    run_command = run or subprocess.run
    write_file = write_fn or write
    with (root / "routes.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        before = fragment.read_text() if fragment.is_file() else None
        if before is not None and not before.startswith(owner):
            raise RuntimeError(f"The Caddy route for {name} belongs to another owner.")
        links = urls(name, config, services)
        check_directory(config)
        check_collisions(root, fragment, links)
        prior_cert = ca.read_text() if ca.is_file() else None
        render_ca = ca if services is None else zulip_ca
        after = owner + render(name, links, ports, render_ca, selected)
        if before == after and prior_cert == certificate:
            return
        try:
            if certificate is not None:
                write_file(ca, certificate)
            write_file(fragment, after)
            _reload(root, run_command)
        except (OSError, subprocess.SubprocessError) as error:
            write_file(fragment, before)
            write_file(ca, prior_cert)
            raise RuntimeError(f"Could not reload Caddy for {name}.") from error


def remove(  # noqa: PLR0913 -- route transaction needs explicit dependencies
    config: dict[str, Any],
    owner: str,
    *,
    fragment_name: str,
    directory_fn: Callable[[dict[str, Any]], Path] | None = None,
    admin_fn: Callable[[Path], bool] | None = None,
    run: Callable[..., Any] | None = None,
    write_fn: Callable[[Path, str | None], None] | None = None,
) -> bool:
    """Remove one owned fragment; return true when Caddy may still serve it.

    A missing root or admin socket is an offline removal, not an implicit route
    deletion elsewhere. The caller decides whether to keep its state record.
    """
    root = Path(config["caddy_directory"])
    sites = root / "sites"
    if Path(fragment_name).name != fragment_name or fragment_name in {"", ".", ".."}:
        raise ValueError("Caddy fragment name must be a plain file name")
    fragment = sites / fragment_name
    ca = sites / f"{fragment.stem}.crt"
    if not root.is_dir():
        return True
    check_directory = directory_fn or directory
    check_admin = admin_fn or admin_available
    run_command = run or subprocess.run
    write_file = write_fn or write
    with (root / "routes.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        before = fragment.read_text() if fragment.is_file() else None
        if before is not None and not before.startswith(owner):
            raise RuntimeError(
                "The Caddy route belongs to another owner; nothing deleted."
            )
        if before is None:
            offline = not check_admin(root)
            ca.unlink(missing_ok=True)
            return offline
        if not check_admin(root):
            write_file(fragment, None)
            write_file(ca, None)
            return True
        prior_cert = ca.read_text() if ca.is_file() else None
        try:
            check_directory(config)
            write_file(fragment, None)
            _reload(root, run_command)
        except (OSError, subprocess.SubprocessError) as error:
            write_file(fragment, before)
            write_file(ca, prior_cert)
            raise RuntimeError(
                "Could not reload Caddy while removing the route."
            ) from error
        ca.unlink(missing_ok=True)
        return False
