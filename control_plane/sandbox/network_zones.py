"""Validate the optional split policy and classify explicit Campo role pools."""

from typing import Any

from control_plane.sandbox import settings, staffing


def parse(conf: dict[str, Any]) -> dict[str, Any]:
    if "network_zones" not in conf:
        return {}
    if conf.get("internet_access") is True:
        raise ValueError(
            "internet_access: true cannot be combined with network_zones; "
            "remove internet_access: true and list public-research roles under "
            "network_zones.research.roles instead"
        )
    zones = settings.mapping(conf["network_zones"], {"research"}, "network_zones")
    label = "network_zones.research"
    research = settings.mapping(
        zones.get("research"), {"roles", "vault", "git_host"}, label
    )
    roles = research.get("roles")
    if not isinstance(roles, list):
        raise ValueError(f"{label}.roles must be a list of role pool names")
    roles = [staffing.slug(role, f"{label}.roles entry") for role in roles]
    if len(set(roles)) != len(roles):
        raise ValueError(f"{label}.roles must not contain duplicates")
    vault = research.get("vault", "none")
    if vault not in ("none", "read-only"):
        raise ValueError(f"{label}.vault must be none or read-only")
    if research.get("git_host", False) is not False:
        raise ValueError(f"{label}.git_host must be false")
    return {
        "network_zones": {
            "research": {"roles": roles, "vault": vault, "git_host": False}
        }
    }


def declared(config: dict[str, Any], zone: str) -> bool:
    """Whether the policy still asks for this zone at all."""
    return bool(config.get("network_zones", {}).get(zone))


def zone_for(config: dict[str, Any], agent: dict[str, Any]) -> str:
    """Use explicit campoRole, never agent identity or the Paperclip job title."""
    research = config.get("network_zones", {}).get("research", {})
    return (
        "research"
        if staffing.role_of(agent) in research.get("roles", [])
        else "private"
    )
