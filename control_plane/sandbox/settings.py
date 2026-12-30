"""The operator-facing sandbox YAML and its canonical, non-secret values."""

import difflib
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from control_plane.common import constants
from control_plane.common.yaml_io import atomic_write_text
from control_plane.common.yaml_io import (
    file_ref as file_ref,
)
from control_plane.common.yaml_io import (
    integer as integer,
)
from control_plane.common.yaml_io import (
    mapping as mapping,
)
from control_plane.common.yaml_io import (
    read_private as read_private,
)
from control_plane.common.yaml_io import (
    read_yaml as read_yaml,
)

atomic_text = atomic_write_text

# Values are mixed: sizes are integers, `base` is an image path or None.
DEFAULT_VM: dict[str, Any] = {"cpus": 3, "memory_gib": 8, "disk_gib": 64, "base": None}


def revision(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("revision must be a full, lowercase Git commit ID")
    return value


PACKAGE_PATHS = {
    "npm_path": "/repository/campo-npm/",
    "pypi_path": "/repository/campo-pypi/simple/",
}


def package_settings(value: object, directory: Path) -> dict[str, Any] | None:
    if value is None:
        return None
    keys = {"port", "ca_file", "minimum_age_days", *PACKAGE_PATHS}
    config = PACKAGE_PATHS | mapping(value, keys, "packages")
    integer(config.get("port"), 1024, 65535, "packages.port")
    config.setdefault("minimum_age_days", 3)
    integer(config["minimum_age_days"], 0, 365, "packages.minimum_age_days")
    config["ca_file"] = file_ref(config.get("ca_file"), directory, "packages.ca_file")
    for field in PACKAGE_PATHS:
        if not isinstance(config[field], str) or not re.fullmatch(
            r"/(?:[a-zA-Z0-9_-]+/)+", config[field]
        ):
            raise ValueError(
                f"packages.{field} must be an absolute registry path ending in /"
            )
    return config


def browser_access(value: object, directory: Path) -> dict[str, Any]:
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


def organization_seed(value: object) -> dict[str, Any]:
    from control_plane.sandbox import organization, staffing

    seed = mapping(value, {"lead_instructions", "peers"}, "organization")
    lead = seed.get("lead_instructions")
    peers = seed.get("peers")
    if not isinstance(lead, str) or not lead.strip() or not isinstance(peers, list):
        raise ValueError("organization needs lead_instructions and a peers list")
    ids, names = set(), {"campo agent"}
    for item in peers:
        peer = mapping(
            item,
            {
                "id",
                "name",
                "instructions",
                "can_hire",
                "role",
                "reports_to",
                *organization.PEER_OPTIONS,
            },
            "organization peer",
        )
        role_id, name, instructions = (
            peer.get(key) for key in ("id", "name", "instructions")
        )
        role_id = staffing.slug(role_id, "An organization peer ID")
        if not isinstance(name, str) or not name.strip() or name != name.strip():
            raise ValueError(
                "organization peers need a name without surrounding spaces"
            )
        if "instructions" in peer and not isinstance(instructions, str):
            raise ValueError("organization peer instructions must be text")
        if (
            role_id in ids
            or name.casefold() in names
            or type(peer.get("can_hire", False)) is not bool
        ):
            raise ValueError(
                "organization peers need unique IDs and names and a boolean can_hire"
            )
        if "role" in peer:
            staffing.slug(peer["role"], "An organization peer role")
        if "reports_to" in peer:
            staffing.slug(peer["reports_to"], "An organization peer manager identity")
        ids.add(role_id)
        names.add(name.casefold())
    pools = {peer.get("role", "peer") for peer in peers} | {"peer", "secretary"}
    if ids & pools or pools & {"lead", "board-secretary"}:
        raise ValueError(
            "organization peer IDs cannot equal a role pool name; rename the peer or its role"
        )
    for peer in peers:
        staffing.spec_of(organization.peer_spec(peer))
    return seed


def check_seed_models(seed: dict[str, Any] | None, plan: dict[str, Any]) -> None:
    if seed is None:
        return
    if plan.get("model") is None:
        raise ValueError("organization requires a model")
    for peer in seed["peers"]:
        model = peer.get("model")
        if model is not None and model not in plan.get("catalog", {}):
            raise ValueError("An organization peer's model must name a key in models.")


def host_settings() -> dict[str, Any]:
    from control_plane.sandbox.models import host_connection

    file = constants.xdg_config_dir() / "connections.yml"
    try:
        raw = read_yaml(file)
    except FileNotFoundError:
        return {}
    host = mapping(raw, {"access", "connections"}, "Campo host settings")
    connections = host.get("connections", {})
    if not isinstance(connections, dict):
        raise ValueError("Campo host connections must be a mapping.")
    result = {
        "connections": {
            name: host_connection(value, file.parent)
            for name, value in connections.items()
        }
    }
    if "access" in host:
        result["access"] = browser_access(host["access"], file.parent)
    return result


def host_access() -> dict[str, Any] | None:
    value: dict[str, Any] | None = host_settings().get("access")
    return value


def load(
    path: Path,
    *,
    default_revision: Callable[[], str],
    default_access: Callable[[], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    from control_plane.routing import config as routing_config
    from control_plane.sandbox import (
        actions,
        approvals,
        compute,
        delivery,
        experiments,
        missions,
        network_zones,
        project_tools,
        routines,
        worker_limits,
        worker_parking,
    )
    from control_plane.sandbox.models import model_plan, validate_catalog_aliases
    from control_plane.sandbox.vault import files_settings
    from control_plane.sandbox.vault import settings as vault_settings

    conf = mapping(
        read_yaml(path),
        {
            "revision",
            "vm",
            "models",
            "agent_models",
            "agent_approvals",
            "project_tools",
            "default_model",
            "packages",
            "access",
            "organization",
            "board",
            "internet_access",
            "network_zones",
            "compute",
            "experiments",
            "worker_limits",
            "worker_parking",
            "vault",
            "files",
            "actions",
            "delivery",
            "routing",
            "routines",
            "missions",
            "git_host",
        },
        "sandbox",
    )
    from control_plane.sandbox import forge_access_config, team_package

    if "organization" in conf:
        # Resolve the package before anything reads the peers. The saved state then
        # holds the full team, and later edits to the package count as a changed seed.
        conf["organization"] = team_package.resolve(conf["organization"], path.parent)
    seed = organization_seed(conf["organization"]) if "organization" in conf else None
    if "board" in conf and type(conf["board"]) is not bool:
        raise ValueError("board must be true or false")
    if conf.get("board") and not conf.get("organization", {}).get("peers"):
        raise ValueError("board requires a seeded organization with peers")
    if "internet_access" in conf and type(conf["internet_access"]) is not bool:
        raise ValueError("internet_access must be true or false")
    zones = network_zones.parse(conf)
    # Routing looks its models up by catalog key and runs before `model_plan`. Check the
    # keys first, or an unquoted number is reported as a faulty pool, not a faulty key.
    if isinstance(conf.get("models"), dict):
        validate_catalog_aliases(conf["models"])
    saved_host = host_settings()
    routing = (
        routing_config.parse(
            conf["routing"],
            conf.get("models"),
            identities(conf),
            path.parent,
            connections=saved_host.get("connections", {}),
        )
        if "routing" in conf
        else None
    )
    plan = model_plan(conf, path.parent)
    check_seed_models(seed, plan)
    tools = project_tools.parse(conf.get("project_tools", {}), path.parent, conf)
    if tools:
        project_tools.check_connections(tools, saved_host.get("connections", {}))
    vm = DEFAULT_VM | mapping(conf.get("vm", {}), set(DEFAULT_VM), "vm")
    for field, minimum, maximum in (
        ("cpus", 1, 128),
        ("memory_gib", 2, 512),
        ("disk_gib", 32, 4096),
    ):
        integer(vm[field], minimum, maximum, "vm." + field)
    if vm["base"] is not None:
        vm["base"] = file_ref(vm["base"], path.parent, "vm.base")
    if "access" in conf:
        access = (
            None
            if conf["access"] is False
            else browser_access(conf["access"], path.parent)
        )
    else:
        access = default_access() if default_access else None
    return {
        "revision": revision(
            conf["revision"] if "revision" in conf else default_revision()
        ),
        "vm": vm,
        **plan,
        **({"project_tools": tools} if tools else {}),
        **(
            {"git_host": forge_access_config.parse(conf["git_host"])}
            if "git_host" in conf
            else {}
        ),
        **({"routing": routing} if routing else {}),
        **routines.parse(conf),
        **missions.parse(conf),
        **vault_settings(conf.get("vault"), path.parent),
        **files_settings(conf.get("files"), path.parent),
        **({"organization": seed} if seed is not None else {}),
        **({"access": access} if access else {}),
        **strict_flag(conf, "board"),
        **strict_flag(conf, "internet_access"),
        **zones,
        **compute.parse(conf, vm["cpus"], managed=bool(plan.get("model"))),
        **worker_parking.parse(conf, vm["memory_gib"], managed=bool(plan.get("model"))),
        **worker_limits.parse(conf, managed=bool(plan.get("model"))),
        **experiments.parse(conf, managed=bool(plan.get("model"))),
        **(
            {"actions": actions.require_runner_host(actions.parse(conf["actions"]))}
            if "actions" in conf
            else {}
        ),
        **(
            {"delivery": delivery.parse(conf["delivery"], path.parent, routing)}
            if "delivery" in conf
            else {}
        ),
        **(
            {"agent_approvals": approvals.parse(conf["agent_approvals"])}
            if "agent_approvals" in conf
            else {}
        ),
        **(
            {"packages": package_settings(conf.get("packages"), path.parent)}
            if "packages" in conf
            else {}
        ),
    }


def identities(conf: dict[str, Any]) -> set[str]:
    """Stable staffing identities declared by this sandbox."""
    names = {"lead"}
    if conf.get("board"):
        from control_plane.sandbox.models import SECRETARY

        names.add(SECRETARY)
    return names | {
        peer["id"] for peer in conf.get("organization", {}).get("peers", [])
    }


def catalog_settings(value: dict[str, Any] | None) -> dict[str, Any]:
    """Staged catalog routes, replayable as `model_plan`'s `catalog` output."""
    from control_plane.sandbox.models import saved_route

    if value is None:
        return {}
    return {
        "catalog": {
            alias: saved_route(route, Path.cwd()) for alias, route in value.items()
        }
    }


def strict_flag(state: dict[str, Any], name: str) -> dict[str, Any]:
    """A true/false setting, kept out of the record when it was never set."""
    if name not in state:
        return {}
    if type(state[name]) is not bool:
        raise ValueError(f"{name} must be true or false")
    return {name: state[name]}


def applied(state: dict[str, Any]) -> dict[str, Any]:
    """Return the canonical resolved configuration used to diff and apply state."""
    from control_plane.sandbox import (
        compute,
        experiments,
        network_zones,
        project_tools,
        worker_limits,
        worker_parking,
    )
    from control_plane.sandbox.models import saved_route
    from control_plane.sandbox.vault import files_settings
    from control_plane.sandbox.vault import settings as vault_settings

    vm = state.get("vm", DEFAULT_VM | {"base": state.get("base")})
    model = state.get("model")
    config = {
        "revision": revision(state["revision"]),
        "vm": vm,
        **({"model": saved_route(model, Path.cwd())} if model else {}),
        **vault_settings(state.get("vault"), Path.cwd()),
        **files_settings(state.get("files"), Path.cwd()),
        **catalog_settings(state.get("catalog")),
    }
    if "agent_models" in state:
        config["agent_models"] = {
            role: saved_route(route, Path.cwd())
            for role, route in state["agent_models"].items()
        }
    if "packages" in state:
        config["packages"] = package_settings(state["packages"], Path.cwd())
    if "access" in state:
        config["access"] = browser_access(state["access"], Path.cwd())
    if "organization" in state:
        config["organization"] = organization_seed(state["organization"])
    config.update(strict_flag(state, "board"))
    config.update(strict_flag(state, "internet_access"))
    config.update(network_zones.parse(state))
    config.update(
        compute.parse(
            state,
            config["vm"].get("cpus", DEFAULT_VM["cpus"]),
            managed=bool(config.get("model")),
        )
    )
    config.update(
        worker_parking.parse(
            state, vm.get("memory_gib", DEFAULT_VM["memory_gib"]), managed=bool(model)
        )
    )
    config.update(worker_limits.parse(state, managed=bool(model)))
    config.update(experiments.parse(state, managed=bool(config.get("model"))))
    for field in (
        "agent_approvals",
        "actions",
        "delivery",
        "routing",
        "routines",
        "missions",
    ):
        if field in state:
            config[field] = state[field]
    if "git_host" in state:
        from control_plane.sandbox import forge_access_config

        config["git_host"] = forge_access_config.parse(state["git_host"])
    tools = project_tools.parse(state.get("project_tools", {}), Path.cwd(), config)
    if tools:
        config["project_tools"] = tools
    return config


def _export_routing(routing: dict[str, Any]) -> dict[str, Any]:
    pools: dict[str, Any] = {}
    for name, pool in (routing.get("pools") or {}).items():
        item = {
            "models": list(pool["models"]),
            "default_tier": pool["default_tier"],
            "max_open": dict(pool["max_open"]),
        }
        if pool.get("standby"):
            item["standby"] = pool["standby"]
        pools[name] = item
    return {
        "enabled": routing["enabled"],
        "pools": pools,
        "cooldown": dict(routing["cooldown"]),
        "escalate_after_hours": routing["escalate_after_hours"],
        **({"ownership": routing["ownership"]} if routing.get("ownership") else {}),
    }


def export(state: dict[str, Any]) -> dict[str, Any]:
    """Export applied state as sandbox YAML settings accepted by `load()`."""
    from control_plane.sandbox.models import export_models

    config = applied(state)
    export_models(config)
    parking = config.get("worker_parking", {})
    if parking.get("automatic"):
        # Leave `enabled` out, so reloading the export keeps it a default.
        config["worker_parking"] = {
            key: value
            for key, value in parking.items()
            if key not in ("enabled", "automatic")
        }
    if isinstance(config.get("routing"), dict):
        config["routing"] = _export_routing(config["routing"])
    return config


def document(value: dict[str, Any] | list[dict[str, Any]]) -> str:
    # JSON is a YAML subset; quote strings without interpolating operator inputs.
    return json.dumps(value, indent=2) + "\n"


def difference(before: dict[str, Any] | None, after: dict[str, Any]) -> str:
    return "".join(
        difflib.unified_diff(
            document(before).splitlines(True) if before is not None else [],
            document(after).splitlines(True),
            fromfile="applied",
            tofile="proposed",
        )
    )


def atomic_json(path: Path, value: dict[str, Any] | list[dict[str, Any]]) -> None:
    atomic_text(path, document(value))
