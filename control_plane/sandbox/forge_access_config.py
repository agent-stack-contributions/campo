"""Parse the optional Git host access rules in sandbox settings."""

import re
from importlib import import_module
from typing import Any

from control_plane.common.constants import SLUG
from control_plane.sandbox import settings

policy = import_module("components.git-host.forgejo.agent-access.policy")
ROLES = set(policy.ROLES)
PROBE = "campo-access-probe"


def subjects(value: object) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(name, str) and SLUG.fullmatch(name) for name in value
    ):
        raise ValueError("Git host access subjects must be a list of lowercase names.")
    if len(set(value)) != len(value):
        raise ValueError("A Git host access subject appears more than once in a list.")
    return value


def parse(value: object) -> dict[str, Any]:
    git_host = settings.mapping(value, {"access"}, "git_host")
    if "access" not in git_host:
        return {}
    access = settings.mapping(
        git_host["access"], {"repositories", "self_heal"}, "git_host.access"
    )
    # Enable automatic repair of revoked lead tokens by default so unattended
    # sandboxes recover from token loss without manual intervention; the timer
    # still refuses to change team memberships or override wrong grants.
    heal = access.get("self_heal", True)
    if not isinstance(heal, bool):
        raise ValueError("git_host.access.self_heal must be true or false.")
    if "repositories" not in access:
        return {"access": {"self_heal": heal}}
    rows = access.get("repositories")
    if not isinstance(rows, dict) or len(rows) > policy.MAX_REPOSITORIES:
        raise ValueError(
            "git_host.access.repositories must map at most 20 aliases to rules."
        )
    repositories = {}
    for alias, raw_rule in rows.items():
        if (
            not isinstance(alias, str)
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", alias)
            or alias == PROBE
        ):
            raise ValueError("Invalid or reserved repository alias in git_host.access.")
        rule = settings.mapping(
            raw_rule, ROLES | {"identities"}, "Git host access rule"
        )
        identities = settings.mapping(
            rule.get("identities", {}), ROLES, "Git host access identities"
        )
        repositories[alias] = {
            role: subjects(rule.get(role, [])) for role in sorted(ROLES)
        } | {
            "identities": {role: subjects(names) for role, names in identities.items()},
        }
    return {"access": {"repositories": repositories, "self_heal": heal}}
