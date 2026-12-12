"""Parse the optional Forgejo access rules in sandbox settings."""

import re
from importlib import import_module
from typing import Any

from control_plane.sandbox import settings

policy = import_module("components.forge.forgejo.agent-access.policy")
ROLES = set(policy.ROLES)
PROBE = "campo-access-probe"
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def subjects(value: object) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(name, str) and SLUG.fullmatch(name) for name in value
    ):
        raise ValueError("Forgejo access subjects must be a list of lowercase names.")
    if len(set(value)) != len(value):
        raise ValueError("A Forgejo access subject appears more than once in a list.")
    return value


def parse(value: object) -> dict[str, Any]:
    forge = settings.mapping(value, {"access"}, "forge")
    if "access" not in forge:
        return {}
    access = settings.mapping(forge["access"], {"repositories"}, "forge.access")
    rows = access.get("repositories")
    if not isinstance(rows, dict) or len(rows) > policy.MAX_REPOSITORIES:
        raise ValueError(
            "forge.access.repositories must map at most 20 aliases to rules."
        )
    repositories = {}
    for alias, raw_rule in rows.items():
        if (
            not isinstance(alias, str)
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", alias)
            or alias == PROBE
        ):
            raise ValueError("Invalid or reserved repository alias in forge.access.")
        rule = settings.mapping(raw_rule, ROLES | {"identities"}, "Forgejo access rule")
        identities = settings.mapping(
            rule.get("identities", {}), ROLES, "Forgejo access identities"
        )
        repositories[alias] = {
            role: subjects(rule.get(role, [])) for role in sorted(ROLES)
        } | {
            "identities": {role: subjects(names) for role, names in identities.items()},
        }
    return {"access": {"repositories": repositories}}
