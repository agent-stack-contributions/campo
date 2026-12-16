"""The operator-facing sandbox YAML and its canonical, non-secret values."""

import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

DEFAULT_VM = {"cpus": 3, "memory_gib": 8, "disk_gib": 64, "base": None}


def revision(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("revision must be a full, lowercase Git commit ID")
    return value


def mapping(value: object, keys: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or value.keys() - keys:
        raise ValueError(f"Invalid {label} mapping (unknown fields or not a mapping)")
    return value


def integer(value: object, low: int, high: int, label: str) -> None:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{label} must be an integer between {low} and {high}")


def file_ref(value: object, directory: Path, label: str) -> str:
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
        raise ValueError(f"{label} must be a file path")
    return str((directory / value).absolute())


def model_settings(value: object, directory: Path) -> dict[str, Any] | None:
    if value is None:
        return None
    model = mapping(value, {"name", "port", "transport", "api_key_file"}, "model")
    name = model.get("name")
    if not isinstance(name, str) or not re.fullmatch(
        r"[A-Za-z0-9._:/@+~-]{1,200}", name
    ):
        raise ValueError("model.name must be an endpoint model ID")
    integer(model.get("port"), 1, 65535, "model.port")
    transport = model.get("transport", "chat_completions")
    if transport not in ("chat_completions", "responses"):
        raise ValueError("model.transport must be chat_completions or responses")
    result = {"name": name, "port": model["port"], "transport": transport}
    if "api_key_file" in model:
        result["api_key_file"] = file_ref(
            model["api_key_file"], directory, "model.api_key_file"
        )
    return result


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
    if plan["model"] is None:
        raise ValueError("organization requires a model")
    for peer in seed["peers"]:
        model = peer.get("model")
        if model is not None and model not in plan.get("catalog", {}):
            raise ValueError("An organization peer's model must name a key in models.")


def read_yaml(path: Path) -> object:
    try:
        from ruamel.yaml import YAML
        from ruamel.yaml.error import YAMLError
    except ImportError as error:
        raise RuntimeError(
            "Set up the checkout's Python environment using the sandbox guide "
            "(docs/sandbox.md)."
        ) from error
    try:
        return YAML(typ="safe").load(path.read_text())
    except YAMLError:
        # YAML exceptions can quote the input; never log its contents.
        raise ValueError(
            f"Invalid YAML in {path} (syntax or duplicate fields)"
        ) from None


def host_settings() -> dict[str, Any]:
    from control_plane.sandbox.models import host_connection

    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    file = config / "campo/host.yml"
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
        network_zones,
        project_tools,
        routines,
    )
    from control_plane.sandbox.models import model_plan
    from control_plane.sandbox.vault import files_settings
    from control_plane.sandbox.vault import settings as vault_settings

    conf = mapping(
        read_yaml(path),
        {
            "revision",
            "vm",
            "model",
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
            "vault",
            "files",
            "actions",
            "delivery",
            "routing",
            "routines",
            "forge",
        },
        "sandbox",
    )
    from control_plane.sandbox import forge_access_config

    seed = organization_seed(conf["organization"]) if "organization" in conf else None
    if "board" in conf and type(conf["board"]) is not bool:
        raise ValueError("board must be true or false")
    if conf.get("board") and not conf.get("organization", {}).get("peers"):
        raise ValueError("board requires a seeded organization with peers")
    if "internet_access" in conf and type(conf["internet_access"]) is not bool:
        raise ValueError("internet_access must be true or false")
    zones = network_zones.parse(conf)
    routing = (
        routing_config.parse(
            conf["routing"],
            conf.get("models"),
            identities(conf),
            path.parent,
        )
        if "routing" in conf
        else None
    )
    plan = model_plan(conf, path.parent)
    check_seed_models(seed, plan)
    tools = project_tools.parse(conf.get("project_tools", {}), path.parent, conf)
    if tools:
        project_tools.check_connections(tools, host_settings().get("connections", {}))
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
            {"forge": forge_access_config.parse(conf["forge"])}
            if "forge" in conf
            else {}
        ),
        **({"routing": routing} if routing else {}),
        **routines.parse(conf),
        **vault_settings(conf.get("vault"), path.parent),
        **files_settings(conf.get("files"), path.parent),
        **({"organization": seed} if seed is not None else {}),
        **({"access": access} if access else {}),
        **strict_flag(conf, "board"),
        **strict_flag(conf, "internet_access"),
        **zones,
        **compute.parse(conf, vm["cpus"], managed=bool(plan["model"])),
        **experiments.parse(conf, managed=bool(plan["model"])),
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
    from control_plane.sandbox import compute, experiments, network_zones, project_tools
    from control_plane.sandbox.models import saved_route
    from control_plane.sandbox.vault import files_settings
    from control_plane.sandbox.vault import settings as vault_settings

    vm = state.get("vm", DEFAULT_VM | {"base": state.get("base")})
    model = state.get("model")
    config = {
        "revision": revision(state["revision"]),
        "vm": vm,
        "model": saved_route(model, Path.cwd()) if model else None,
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
            managed=bool(config["model"]),
        )
    )
    config.update(experiments.parse(state, managed=bool(config["model"])))
    for field in ("agent_approvals", "actions", "delivery", "routing", "routines"):
        if field in state:
            config[field] = state[field]
    if "forge" in state:
        from control_plane.sandbox import forge_access_config

        config["forge"] = forge_access_config.parse(state["forge"])
    tools = project_tools.parse(state.get("project_tools", {}), Path.cwd(), config)
    if tools:
        config["project_tools"] = tools
    return config


def document(value: dict[str, Any] | list[dict[str, Any]]) -> str:
    # JSON is a YAML subset; quote strings without interpolating operator inputs.
    return json.dumps(value, indent=2) + "\n"


def atomic_json(path: Path, value: dict[str, Any] | list[dict[str, Any]]) -> None:
    atomic_text(path, document(value))


def atomic_text(path: Path, text: str) -> None:
    """Publish a complete private file using a fresh 0600 sibling."""
    with NamedTemporaryFile(
        dir=path.parent, mode="w", encoding="utf-8", delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def read_private(path: Path) -> str | None:
    """Return a nonblank credential, or None for a missing or blank file."""
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except FileNotFoundError:
        return None
