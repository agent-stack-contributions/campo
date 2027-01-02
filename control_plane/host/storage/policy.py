"""Explicit host limits for each Hermes profile."""

from dataclasses import dataclass
from typing import Any


def _mapping(value: Any, allowed: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    extra = sorted(set(value) - allowed)
    if extra:
        raise ValueError(f"{label} has unknown keys: {', '.join(extra)}")
    return value


@dataclass(frozen=True)
class DumpRetention:
    min_age_hours: int
    max_age_hours: int
    max_bytes: int


def parse_retention(profile: dict[str, Any], label: str) -> DumpRetention | None:
    if "dump_retention" not in profile:
        return None
    label += ".dump_retention"
    keys = {"min_age_hours", "max_age_hours", "max_bytes"}
    data = _mapping(profile["dump_retention"], keys, label)
    for key in sorted(keys):
        if type(data.get(key)) is not int or data[key] <= 0:
            raise ValueError(f"{label}.{key} must be a positive integer")
    limits = DumpRetention(**data)
    if limits.min_age_hours > limits.max_age_hours:
        raise ValueError(f"{label}.min_age_hours exceeds max_age_hours")
    return limits


@dataclass(frozen=True)
class ArchiveRetention:
    min_age_hours: int = 24
    max_deletions: int = 1000
    timeout_seconds: int = 60


def parse_archives(profile: dict[str, Any], label: str) -> ArchiveRetention | None:
    if "archive_retention" not in profile:
        return None
    label += ".archive_retention"
    data = _mapping(
        profile["archive_retention"],
        {"min_age_hours", "max_deletions", "timeout_seconds"},
        label,
    )
    for key, value in data.items():
        if type(value) is not int or value < 1:
            raise ValueError(f"{label}.{key} must be a positive integer")
    policy = ArchiveRetention(**data)
    if policy.min_age_hours < 24 or policy.timeout_seconds > 3600:
        raise ValueError(
            f"{label} requires age >= 24 hours and timeout <= 3600 seconds"
        )
    return policy
