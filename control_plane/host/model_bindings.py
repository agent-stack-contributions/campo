"""Resolve host models and the accounts that share an allowance."""

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from control_plane.common.constants import validate_slug
from control_plane.common.model_routes import EFFORTS
from control_plane.routing import readings


def _mapping(value: Any, allowed: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    if extra := sorted(set(value) - allowed):
        raise ValueError(f"{label} has unknown keys: {', '.join(extra)}")
    return value


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    cleaned = value.strip()
    if any(ch in cleaned for ch in ("\n", "\r")):
        raise ValueError(f"{label} must be a single line")
    return cleaned


def _opt_text(data: dict[str, Any], key: str, prefix: str) -> str | None:
    return _text(data[key], f"{prefix}.{key}") if key in data else None


@dataclass(frozen=True)
class ModelBinding:
    provider: str
    name: str
    base_url: str | None = None
    reasoning_effort: str | None = None
    quota_group: str | None = None


def _parse_model(raw: Any, label: str) -> ModelBinding:
    data = _mapping(
        raw, {"provider", "name", "base_url", "reasoning_effort", "quota_group"}, label
    )
    provider = _text(data.get("provider"), f"{label}.provider")
    name = _text(data.get("name"), f"{label}.name")
    base_url = _opt_text(data, "base_url", label)
    effort = _opt_text(data, "reasoning_effort", label)
    if effort is not None and effort not in EFFORTS:
        raise ValueError(
            f"{label}.reasoning_effort must be one of {', '.join(sorted(EFFORTS))}"
        )
    group = (
        validate_slug(data["quota_group"], f"{label}.quota_group")
        if "quota_group" in data
        else None
    )
    return ModelBinding(
        quota_group=group,
        provider=provider,
        name=name,
        base_url=base_url,
        reasoning_effort=effort,
    )


def parse_models(raw: Any) -> dict[str, ModelBinding]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not raw:
        raise ValueError("models must be a non-empty mapping")
    catalog: dict[str, ModelBinding] = {}
    for alias, entry in raw.items():
        key = validate_slug(alias, "models key")
        catalog[key] = _parse_model(entry, f"models.{key}")
    return catalog


def resolve_profile_model(
    raw_model: Any,
    label: str,
    models: dict[str, ModelBinding],
    default_model: str | None,
) -> tuple[ModelBinding, str | None]:
    if raw_model is None:
        if default_model is None:
            raise ValueError(f"{label}.model is required unless default_model is set")
        return models[default_model], default_model
    if isinstance(raw_model, str):
        if raw_model not in models:
            raise ValueError(f"{label}.model must name a key in models: {raw_model}")
        return models[raw_model], raw_model
    return _parse_model(raw_model, f"{label}.model"), None


def quota_group(model: ModelBinding) -> str:
    """Return explicit account quota group, defaulting to provider/model."""
    return model.quota_group or f"{model.provider}/{model.name}"


def allowance_settings(
    raw: Any, profiles: Iterable[Any], custom: Path | None
) -> dict[str, Any] | None:
    data = _mapping(raw, {"allowance"}, "routing")
    groups: dict[str, str] = {}
    for profile in profiles:
        model = profile.model
        key = profile.model_key or model.name
        group = quota_group(model)
        if groups.setdefault(key, group) != group:
            raise ValueError(
                f"conflicting quota groups for {key}; use distinct model keys"
            )
    if "allowance" not in data:
        return None
    if custom:
        raise ValueError(
            "routing.allowance requires generated routing, not delivery.routing_file"
        )
    return readings.settings(data["allowance"], set(groups.values()))
