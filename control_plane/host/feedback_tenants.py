"""Derive private tenant identifiers from connected-host configuration."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from control_plane.host.config import HostConfig


# These words are public product names or generic role/profile IDs used by the
# shipped examples. Keep full repository paths, compound IDs, dotted hostnames,
# and other derived values private; only exact public words are exempted.
_PUBLIC_PLATFORM_WORDS = frozenset(
    {
        "campo",
        "hermes",
        "paperclip",
        "lead",
        "architect",
        "architecture",
        "reviewer",
        "review",
        "engineer",
        "engineering",
        "quality",
        "build",
        "product",
        "researcher",
        "analyst",
        "evaluator",
        "maintenance",
        "designer",
        "qa",
        "ceo",
        "cto",
    }
)


@dataclass(frozen=True)
class TenantDenylist:
    """Private literal values derived from host configuration, never a report."""

    names: tuple[str, ...] = ()
    hostnames: tuple[str, ...] = ()
    addresses: tuple[str, ...] = ()


def _add_url(
    names: set[str], hostnames: set[str], addresses: set[str], raw: Any
) -> None:
    if not isinstance(raw, str) or not raw.strip():
        return
    value = raw.strip()
    names.add(value)
    parsed = urlsplit(value if "://" in value else f"//{value}")
    host = parsed.hostname
    if not host:
        return
    host = host.rstrip(".").casefold()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        hostnames.add(host)
    else:
        addresses.add(str(address))


def _repository_names(config: HostConfig, names: set[str]) -> None:
    repositories = [config.git_provider.repository]
    repositories.extend(
        getattr(target, "repository", "") for target in config.delivery.targets
    )
    for repository in repositories:
        if not isinstance(repository, str) or not repository.strip():
            continue
        value = repository.strip()
        names.update({value, *value.split("/")})


def _profile_names(config: HostConfig, names: set[str]) -> None:
    for profile in config.hermes.profiles:
        # Profile IDs are stable tenant-facing identifiers even when the display
        # name is a generic role such as "Reviewer".
        names.add(profile.id)
        if profile.name:
            names.add(profile.name)
        for identity in (profile.git, profile.zulip):
            if identity is None:
                continue
            for attribute in ("name", "email"):
                value = getattr(identity, attribute, None)
                if isinstance(value, str) and value.strip():
                    names.add(value.strip())


def tenant_denylist(config: HostConfig) -> TenantDenylist:
    """Collect tenant identifiers without reading any credential file."""
    names: set[str] = {config.name, *config.feedback.blocked_terms}
    hostnames: set[str] = set()
    addresses: set[str] = set()
    for value in (
        config.paperclip.public_url,
        getattr(config.zulip, "url", None),
        getattr(config.zulip, "internal_url", None),
        config.git_provider.url,
        config.name,
    ):
        _add_url(names, hostnames, addresses, value)
    _repository_names(config, names)
    _profile_names(config, names)
    if "." in config.name and not any(ch in config.name for ch in ":/@"):
        hostnames.add(config.name.casefold())
    try:
        addresses.add(str(ipaddress.ip_address(config.name)))
    except ValueError:
        pass
    blocked_terms = {term.casefold() for term in config.feedback.blocked_terms}
    names = {
        name
        for name in names
        if name.casefold() in blocked_terms
        or name.strip().casefold() not in _PUBLIC_PLATFORM_WORDS
    }
    # A single-label hostname such as paperclip is just as generic as the
    # corresponding profile word. Dotted hostnames remain private, and full URLs
    # remain in names so the scanner still rejects them.
    hostnames = {
        hostname
        for hostname in hostnames
        if hostname.casefold() in blocked_terms
        or "." in hostname
        or hostname.casefold() not in _PUBLIC_PLATFORM_WORDS
    }
    # Operator-supplied terms always win over the public-word exemption.
    names.update(config.feedback.blocked_terms)
    return TenantDenylist(
        names=tuple(sorted(names, key=str.casefold)),
        hostnames=tuple(sorted(hostnames)),
        addresses=tuple(sorted(addresses)),
    )
