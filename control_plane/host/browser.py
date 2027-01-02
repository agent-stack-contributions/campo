"""Connected-host private HTTPS routes and their recoverable state record."""

from __future__ import annotations

import fcntl
import json
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from control_plane.common import browser_access as routes
from control_plane.common.constants import CheckResult, validate_slug
from control_plane.common.yaml_io import atomic_write_json
from control_plane.host.browser_config import ACCESS_HINT

if TYPE_CHECKING:
    from control_plane.host.config import HostConfig

RECORD_NAME = "browser_access.json"


def record_path(config: HostConfig) -> Path:
    return config.state_dir / RECORD_NAME


def fragment_name(config: HostConfig) -> str:
    return f"campo-host.{config.name}.caddy"


def owner(config: HostConfig) -> str:
    return f"# Campo connected host {config.state_dir.resolve()}\n"


def _record_error(path: Path, error: object) -> RuntimeError:
    return RuntimeError(
        f"Malformed browser route record {path}; nothing was deleted: {error}"
    )


def _validate_record_identity(value: dict[str, Any], path: Path) -> None:
    for key in ("name", "state_dir", "owner", "fragment_name", "public_url"):
        if not isinstance(value.get(key), str) or not value[key]:
            raise _record_error(path, f"{key} must be a non-empty string")
    try:
        validate_slug(value["name"], "browser route record name")
    except ValueError as error:
        raise _record_error(path, error) from error
    fragment = value["fragment_name"]
    if Path(fragment).name != fragment or fragment in {"", ".", ".."}:
        raise _record_error(path, "unsafe fragment_name")
    expected_fragment = f"campo-host.{value['name']}.caddy"
    if fragment != expected_fragment:
        raise _record_error(path, "fragment_name does not match the record name")
    resolved_state = Path(value["state_dir"]).resolve()
    expected_owner = f"# Campo connected host {resolved_state}\n"
    if value["owner"] != expected_owner:
        raise _record_error(path, "owner does not match the resolved state_dir")


def _validate_record_routes(value: dict[str, Any], path: Path) -> None:
    access = value.get("access")
    if not isinstance(access, dict):
        raise _record_error(path, "access must be an object")
    try:
        base = Path(access.get("caddy_directory") or ".")
        value["access"] = routes.browser_access(access, base)
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise _record_error(path, error) from error
    ports = value.get("ports")
    if not isinstance(ports, dict) or set(ports) != {"paperclip"}:
        raise _record_error(path, "ports must contain only paperclip")
    if type(ports["paperclip"]) is not int or not 1 <= ports["paperclip"] <= 65535:
        raise _record_error(path, "ports.paperclip must be a valid port")


def read_record(config: HostConfig) -> dict[str, Any] | None:
    path = record_path(config)
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise _record_error(path, error) from error
    if not isinstance(value, dict):
        raise _record_error(path, "expected a JSON object")
    _validate_record_identity(value, path)
    if value["state_dir"] != str(config.state_dir.resolve()):
        raise _record_error(path, "state_dir does not match this host")
    _validate_record_routes(value, path)
    return value


def write_record(config: HostConfig) -> None:
    access = config.browser_access
    if access is None:
        raise RuntimeError(f"Browser access is not configured; {ACCESS_HINT}")
    atomic_write_json(
        record_path(config),
        {
            "version": 1,
            "name": config.name,
            "state_dir": str(config.state_dir.resolve()),
            "owner": owner(config),
            "fragment_name": fragment_name(config),
            "access": access,
            "ports": {"paperclip": config.paperclip.port},
            "public_url": config.paperclip.public_url,
        },
        mode=0o600,
    )


def clear_record(config: HostConfig) -> None:
    record_path(config).unlink(missing_ok=True)


def paperclip_health(
    config: HostConfig, *, port: int | None = None
) -> tuple[bool, str]:
    """Check the loopback health contract needed before publishing routes."""
    selected_port = config.paperclip.port if port is None else port
    url = f"http://127.0.0.1:{selected_port}/api/health"
    try:
        # Bound loopback health checks to 3s so a stalled Paperclip cannot hang
        # route publication; test a stalled loopback server before changing it.
        with urllib.request.urlopen(url, timeout=3) as response:
            body = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError) as error:
        return False, str(error)
    if not isinstance(body, dict):
        return False, "health response is not an object"
    # The pinned health endpoint includes status=ok. Accept a missing status for
    # compatible older images, but never accept an explicitly unhealthy response.
    ready = body.get("bootstrapStatus") == "ready" and body.get("status", "ok") == "ok"
    if ready:
        return True, "HTTP 200; bootstrapStatus ready"
    return False, (
        f"HTTP 200; status={body.get('status')!r} "
        f"bootstrapStatus={body.get('bootstrapStatus')!r}"
    )


def require_claimed(config: HostConfig) -> None:
    ok, detail = paperclip_health(config)
    if ok:
        return
    raise RuntimeError(
        "Refusing to publish private HTTPS routes because Paperclip has not "
        f"claimed its first admin ({detail}). Apply with "
        "paperclip.browser_access: false, claim the admin on "
        f"http://127.0.0.1:{config.paperclip.port}, then turn browser access on."
    )


def _check_new_collisions(config: HostConfig) -> None:
    access = config.browser_access
    if access is None:
        raise RuntimeError(f"Browser access is not configured; {ACCESS_HINT}")
    root = Path(access["caddy_directory"])
    fragment = root / "sites" / fragment_name(config)
    with (root / "routes.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        routes.check_collisions(
            root, fragment, routes.urls(config.name, access, routes.HOST_SERVICES)
        )


def _check_rename(record: dict[str, Any] | None, config: HostConfig) -> None:
    if record is None or not config.paperclip.browser_access:
        return
    if record["name"] != config.name or record["state_dir"] != str(
        config.state_dir.resolve()
    ):
        raise RuntimeError(
            "The registered host name or state directory changed. Turn "
            "paperclip.browser_access: false, apply to withdraw the old route, "
            "then rename or move the host; refusing to move it implicitly."
        )


def _preflight_old(record: dict[str, Any] | None) -> None:
    if record is None:
        return
    root = Path(record["access"]["caddy_directory"])
    if not root.is_dir() or not routes.admin_available(root):
        # Removal has an explicit offline path. Publishing a replacement still
        # validates the new root below, and restoration reports any failure.
        return
    routes.directory(record["access"])


def _check_fragment_owner(fragment: Path, expected_owner: str) -> None:
    if not fragment.exists():
        return
    try:
        text = fragment.read_text(encoding="utf-8")
    except OSError as error:
        raise RuntimeError(
            f"Could not read Caddy fragment {fragment} to verify ownership: {error}"
        ) from error
    if not text.startswith(expected_owner):
        raise RuntimeError(
            f"Caddy fragment {fragment} does not belong to this host; "
            "refusing to overwrite or remove another owner's route."
        )


def _check_orphan(config: HostConfig, record: dict[str, Any] | None) -> None:
    if record is not None or not config.paperclip.browser_access:
        return
    access = config.browser_access
    if access is None:
        raise RuntimeError(f"Browser access is not configured; {ACCESS_HINT}")
    fragment = Path(access["caddy_directory"]) / "sites" / fragment_name(config)
    if fragment.exists():
        raise RuntimeError(
            f"Caddy fragment {fragment} exists without {record_path(config)}. "
            "Restore the state record or remove the fragment explicitly; refusing "
            "to adopt or delete an unrecorded route."
        )


def preflight(config: HostConfig) -> dict[str, Any] | None:
    """Validate old and new Caddy roots before any apply state is written."""
    record = read_record(config)
    _check_rename(record, config)
    access = config.browser_access
    if config.paperclip.browser_access:
        if access is None:
            raise RuntimeError(f"Browser access is not configured; {ACCESS_HINT}")
        # Check the claim first so an unclaimed instance gets the operator recovery
        # instructions even when Caddy is not running yet.
        require_claimed(config)
    _preflight_old(record)
    if record is not None:
        old_fragment = (
            Path(record["access"]["caddy_directory"])
            / "sites"
            / record["fragment_name"]
        )
        _check_fragment_owner(old_fragment, record["owner"])
    _check_orphan(config, record)
    if config.paperclip.browser_access and access is not None:
        routes.directory(access)
        _check_fragment_owner(
            Path(access["caddy_directory"]) / "sites" / fragment_name(config),
            owner(config),
        )
        _check_new_collisions(config)
    return record


def _warn_offline(record: dict[str, Any]) -> None:
    print(
        f"The saved route for {record['public_url']} may remain until Caddy restarts; "
        "restart Caddy before starting another route owner.",
        file=sys.stderr,
    )


def _remove_record_route(record: dict[str, Any]) -> bool:
    offline = routes.remove(
        record["access"], record["owner"], fragment_name=record["fragment_name"]
    )
    if offline:
        _warn_offline(record)
    return offline


def _restore_record_route(record: dict[str, Any]) -> None:
    routes.publish(
        record["name"],
        record["access"],
        record["owner"],
        record["ports"],
        fragment_name=record["fragment_name"],
        services=routes.HOST_SERVICES,
    )


def _publish(config: HostConfig) -> None:
    access = config.browser_access
    if access is None:
        raise RuntimeError(f"Browser access is not configured; {ACCESS_HINT}")
    routes.publish(
        config.name,
        access,
        owner(config),
        {"paperclip": config.paperclip.port},
        fragment_name=fragment_name(config),
        services=routes.HOST_SERVICES,
    )


def _route_failure(config: HostConfig, error: BaseException) -> RuntimeError:
    return RuntimeError(
        f"{error}\nPaperclip loopback http://127.0.0.1:{config.paperclip.port} "
        "still works. The saved route state was kept; rerun `campo host apply`."
    )


def _remove_new_route(config: HostConfig) -> None:
    access = config.browser_access
    if access is None:
        return
    offline = routes.remove(access, owner(config), fragment_name=fragment_name(config))
    if offline:
        print(
            "The new browser route may remain until Caddy restarts; restart Caddy "
            "before starting another route owner.",
            file=sys.stderr,
        )


def _rollback_publish(config: HostConfig, record: dict[str, Any] | None) -> None:
    """Best-effort rollback if writing the record fails after a reload."""
    try:
        _remove_new_route(config)
    except Exception as rollback_error:
        print(
            f"Could not remove the new browser route: {rollback_error}", file=sys.stderr
        )
    if record is not None:
        try:
            _restore_record_route(record)
        except Exception as rollback_error:
            print(
                f"Could not restore the previous browser route: {rollback_error}",
                file=sys.stderr,
            )


def _restore_removed_record(record: dict[str, Any]) -> None:
    try:
        _restore_record_route(record)
    except Exception as rollback_error:
        print(
            f"Could not restore the previous browser route: {rollback_error}",
            file=sys.stderr,
        )


def _rollback_failed_attempt(  # noqa: PLR0913 -- explicit failure state
    config: HostConfig,
    record: dict[str, Any] | None,
    *,
    removed: bool,
    publish_attempted: bool,
    published: bool,
    remove_old: bool,
) -> None:
    if published:
        _rollback_publish(config, record)
        return
    if publish_attempted and (record is None or remove_old):
        # A moved or new route needs explicit cleanup. An in-place update is
        # already restored by the shared route transaction.
        try:
            _remove_new_route(config)
        except Exception as rollback_error:
            print(
                f"Could not remove the new browser route: {rollback_error}",
                file=sys.stderr,
            )
    if removed and record is not None:
        _restore_removed_record(record)


def _handle_apply_error(  # noqa: PLR0913 -- explicit failure state
    config: HostConfig,
    record: dict[str, Any] | None,
    error: Exception,
    *,
    removed: bool,
    publish_attempted: bool,
    published: bool,
    remove_old: bool,
) -> None:
    _rollback_failed_attempt(
        config,
        record,
        removed=removed,
        publish_attempted=publish_attempted,
        published=published,
        remove_old=remove_old,
    )
    if isinstance(error, RuntimeError) and "reload" in str(error).lower():
        raise _route_failure(config, error) from error


def apply_live(config: HostConfig, apply: Callable[[], None]) -> None:
    """Apply services and commit route state only after the matching reload."""
    record = read_record(config)
    _check_rename(record, config)
    enabled = config.paperclip.browser_access
    if record is None and not enabled:
        apply()
        return
    if enabled and config.browser_access is None:
        raise RuntimeError(f"Browser access is not configured; {ACCESS_HINT}")
    _check_orphan(config, record)

    old_fragment = (
        record["fragment_name"] if record is not None else fragment_name(config)
    )
    new_fragment = fragment_name(config)
    old_root = Path(record["access"]["caddy_directory"]) if record is not None else None
    new_root = (
        Path(config.browser_access["caddy_directory"])
        if enabled and config.browser_access is not None
        else None
    )
    remove_old = record is not None and (
        not enabled or old_root != new_root or old_fragment != new_fragment
    )
    removed = False
    publish_attempted = False
    published = False
    try:
        if enabled:
            # The CLI preflight checks before rendering; check again before any
            # direct apply callback so an unclaimed instance is never recreated.
            require_claimed(config)
        if record is not None and remove_old:
            _remove_record_route(record)
            removed = True
        apply()
        if enabled:
            publish_attempted = True
            _publish(config)
            published = True
            write_record(config)
        else:
            clear_record(config)
    except Exception as error:
        _handle_apply_error(
            config,
            record,
            error,
            removed=removed,
            publish_attempted=publish_attempted,
            published=published,
            remove_old=remove_old,
        )
        raise


def doctor(config: HostConfig) -> list[CheckResult]:
    """Report a registered route when its Paperclip upstream is unavailable."""
    try:
        record = read_record(config)
    except RuntimeError as error:
        return [CheckResult("paperclip", "browser route record", False, str(error))]
    if record is None:
        return []
    fragment = (
        Path(record["access"]["caddy_directory"]) / "sites" / record["fragment_name"]
    )
    if not fragment.is_file():
        return [
            CheckResult(
                "paperclip",
                "browser route record",
                False,
                f"record exists but {fragment} is missing; rerun apply",
            )
        ]
    ok, detail = paperclip_health(config, port=record["ports"]["paperclip"])
    if not ok:
        return [
            CheckResult(
                "paperclip",
                f"browser route ({record['public_url']})",
                False,
                f"route is registered but Paperclip is down: {detail}",
                "Start Paperclip or turn browser access off and apply again.",
            )
        ]
    return [
        CheckResult(
            "paperclip",
            f"browser route ({record['public_url']})",
            True,
            "route is registered and Paperclip is healthy",
        )
    ]
