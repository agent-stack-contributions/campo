"""Compatibility wrappers for the shared browser-route generator."""

import subprocess
from pathlib import Path
from typing import Any

from control_plane.common import browser_access as _routes

SERVICES = _routes.SERVICES
browser_access = _routes.browser_access
urls = _routes.urls
render = _routes.render
directory = _routes.directory
write = _routes.write
admin_available = _routes.admin_available
unpublish_offline = _routes.unpublish_offline
check_collisions = _routes.check_collisions


def publish(  # noqa: PLR0913 -- explicit route transaction options
    name: str,
    config: dict[str, Any],
    owner: str,
    ports: dict[str, int],
    *,
    certificate: str | None = None,
    fragment_name: str | None = None,
) -> None:
    selected_fragment = fragment_name or f"campo-{name}.caddy"
    ca = (
        Path(config["caddy_directory"])
        / "sites"
        / f"{Path(selected_fragment).stem}.crt"
    )
    try:
        _routes.publish(
            name,
            config,
            owner,
            ports,
            certificate=certificate,
            fragment_name=selected_fragment,
            services=SERVICES,
            zulip_ca=ca,
            directory_fn=directory,
            run=subprocess.run,
            write_fn=write,
        )
    except RuntimeError as error:
        if "belongs to another owner" in str(error):
            raise RuntimeError(
                f"The Caddy route for {name} belongs to another sandbox."
            ) from error
        if "Could not reload Caddy" in str(error):
            raise RuntimeError(f"Could not reload Caddy for sandbox {name}.") from error
        raise


def remove(config: dict[str, Any], owner: str, *, fragment_name: str) -> bool:
    try:
        return _routes.remove(
            config,
            owner,
            fragment_name=fragment_name,
            directory_fn=directory,
            admin_fn=admin_available,
            run=subprocess.run,
            write_fn=write,
        )
    except RuntimeError as error:
        if "belongs to another owner" in str(error):
            raise RuntimeError(
                "The Caddy route belongs to another sandbox; nothing deleted."
            ) from error
        if "Could not reload Caddy" in str(error):
            name = Path(fragment_name).stem.removeprefix("campo-")
            raise RuntimeError(f"Could not reload Caddy for sandbox {name}.") from error
        raise


def sync(
    name: str,
    config: dict[str, Any] | None,
    instance: str,
    ports: dict[str, int],
    certificate: str | None = None,
) -> None:
    """Retain the old sandbox API for callers outside this repository.

    New code uses publish/remove explicitly. The legacy certificate=None path is
    only a compatibility shim and is no longer used by sandbox lifecycle code.
    """
    if not config:
        return
    fragment = Path(config["caddy_directory"]) / "sites" / f"campo-{name}.caddy"
    if certificate is None and not fragment.exists():
        return
    owner = f"# Campo sandbox {instance}\n"
    if certificate is not None:
        publish(name, config, owner, ports, certificate=certificate)
        return
    unpublish(name, config, instance)


def unpublish(name: str, config: dict[str, Any], instance: str) -> None:
    """Withdraw one sandbox route, including the offline recovery path."""
    fragment_name = f"campo-{name}.caddy"
    fragment = Path(config["caddy_directory"]) / "sites" / fragment_name
    if not fragment.exists():
        return
    offline = remove(
        config, f"# Campo sandbox {instance}\n", fragment_name=fragment_name
    )
    if offline:
        unpublish_offline(fragment, fragment.with_suffix(".crt"))
