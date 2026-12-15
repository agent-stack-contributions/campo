"""Cost model for local GPU inference combining electricity and hardware wear."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

MILLIJOULES_PER_KWH = 3_600_000_000.0
SECONDS_PER_HOUR = 3_600.0
WATTS_PER_KW = 1_000.0


@dataclass(frozen=True)
class PowerModel:
    """Power measurement and wall-plug conversion settings."""

    system_overhead_watts: float = 0.0
    psu_efficiency: float = 1.0
    gpu_indices: tuple[int, ...] | None = None
    fallback_watts: float | None = None


@dataclass(frozen=True)
class MeterConfig:
    """User-configurable pricing and hardware assumptions for a local model endpoint."""

    upstream_url: str
    electricity_per_kwh: float
    listen: tuple[str, int] = ("127.0.0.1", 18820)
    currency_to_usd: float = 1.0
    hardware_allocation_per_hour: float = 0.0
    power: PowerModel = PowerModel()

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> MeterConfig:
        """Validate and construct a MeterConfig from parsed YAML or dict data."""
        upstream = str(raw.get("upstream_url", "")).strip().rstrip("/")
        if not upstream.startswith(("http://", "https://")):
            raise ValueError("upstream_url must start with http:// or https://")
        electricity = _non_negative_float(raw, "electricity_per_kwh", required=True)
        currency_to_usd = _positive_float(raw, "currency_to_usd", default=1.0)
        psu_efficiency = _positive_float(raw, "psu_efficiency", default=1.0)
        if psu_efficiency > 1.0:
            raise ValueError("psu_efficiency must be <= 1.0")
        overhead = _non_negative_float(raw, "system_overhead_watts", default=0.0)
        hardware_per_hour = _resolve_hardware_rate(raw)
        fallback = (
            _non_negative_float(raw, "fallback_watts", required=True)
            if raw.get("fallback_watts") is not None
            else None
        )
        raw_indices = raw.get("gpu_indices")
        indices = _parse_gpu_indices(raw_indices) if raw_indices is not None else None
        listen_port = int(raw.get("listen_port", 18820))
        if not 1 <= listen_port <= 65535:
            raise ValueError("listen_port must be between 1 and 65535")
        return cls(
            upstream_url=upstream,
            electricity_per_kwh=electricity,
            listen=(str(raw.get("listen_host", "127.0.0.1")), listen_port),
            currency_to_usd=currency_to_usd,
            hardware_allocation_per_hour=hardware_per_hour,
            power=PowerModel(
                system_overhead_watts=overhead,
                psu_efficiency=psu_efficiency,
                gpu_indices=indices,
                fallback_watts=fallback,
            ),
        )

    @classmethod
    def from_yaml(cls, path: Path) -> MeterConfig:
        """Load and validate a MeterConfig from a YAML file."""
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError(f"Expected a YAML mapping in {path}")
        return cls.from_mapping(loaded)


@dataclass(frozen=True)
class RequestCost:
    """Computed USD cost and transparent breakdown for one local model request."""

    total_usd: float
    electricity_usd: float
    hardware_wear_usd: float
    energy_kwh: float
    duration_seconds: float
    concurrency_share: float
    power_source: str

    def to_usage_fields(self) -> dict[str, Any]:
        """Return OpenAI-compatible usage.cost and usage.cost_details fields."""
        return {
            "cost": round(self.total_usd, 10),
            "cost_details": {
                "electricity_usd": round(self.electricity_usd, 10),
                "hardware_wear_usd": round(self.hardware_wear_usd, 10),
                "energy_kwh": round(self.energy_kwh, 10),
                "duration_seconds": round(self.duration_seconds, 6),
                "concurrency_share": round(self.concurrency_share, 6),
                "power_source": self.power_source,
            },
        }


def calculate_attributed_cost(
    config: MeterConfig,
    *,
    attributed_seconds: float,
    attributed_energy_mj: float | None,
    wall_seconds: float,
) -> RequestCost | None:
    """Compute electricity + hardware wear USD from already-split time and energy.

    Used by the live proxy ledger, which splits each measured sub-interval equally
    across all overlapping requests so summed attributed energy never exceeds the
    measured GPU energy delta.
    """
    if attributed_seconds < 0 or wall_seconds < 0:
        return None
    gpu_kwh: float | None = None
    power_source: str | None = None
    if attributed_energy_mj is not None and attributed_energy_mj >= 0:
        gpu_kwh = attributed_energy_mj / MILLIJOULES_PER_KWH
        power_source = "nvml_energy_mj"
    elif config.power.fallback_watts is not None:
        gpu_kwh = (
            config.power.fallback_watts
            * attributed_seconds
            / (WATTS_PER_KW * SECONDS_PER_HOUR)
        )
        power_source = "configured_fallback_watts"
    else:
        return None

    overhead_kwh = (
        config.power.system_overhead_watts
        * attributed_seconds
        / (WATTS_PER_KW * SECONDS_PER_HOUR)
    )
    wall_kwh = (gpu_kwh + overhead_kwh) / config.power.psu_efficiency
    electricity_usd = wall_kwh * config.electricity_per_kwh * config.currency_to_usd
    hardware_wear_usd = (
        (attributed_seconds / SECONDS_PER_HOUR)
        * config.hardware_allocation_per_hour
        * config.currency_to_usd
    )
    share = (attributed_seconds / wall_seconds) if wall_seconds > 0 else 1.0
    return RequestCost(
        total_usd=electricity_usd + hardware_wear_usd,
        electricity_usd=electricity_usd,
        hardware_wear_usd=hardware_wear_usd,
        energy_kwh=wall_kwh,
        duration_seconds=wall_seconds,
        concurrency_share=share,
        power_source=power_source,
    )


def calculate_request_cost(
    config: MeterConfig,
    *,
    duration_seconds: float,
    start_energy_mj: int | None,
    end_energy_mj: int | None,
    concurrency_share: float = 1.0,
) -> RequestCost | None:
    """Compute electricity + hardware wear USD for a single-interval request.

    Returns None when neither a valid monotonic hardware energy delta nor
    fallback_watts is available, so unmetered intervals stay honestly unknown.
    """
    if duration_seconds < 0 or concurrency_share <= 0:
        return None
    attributed_energy_mj: float | None = None
    if (
        start_energy_mj is not None
        and end_energy_mj is not None
        and end_energy_mj >= start_energy_mj
    ):
        attributed_energy_mj = (end_energy_mj - start_energy_mj) * concurrency_share
    return calculate_attributed_cost(
        config,
        attributed_seconds=duration_seconds * concurrency_share,
        attributed_energy_mj=attributed_energy_mj,
        wall_seconds=duration_seconds,
    )


def _resolve_hardware_rate(raw: dict[str, Any]) -> float:
    has_direct = raw.get("hardware_allocation_per_hour") is not None
    has_cost = raw.get("hardware_cost") is not None
    has_life = raw.get("hardware_lifetime_hours") is not None
    if has_direct and (has_cost or has_life):
        raise ValueError(
            "Specify either hardware_allocation_per_hour or hardware_cost + hardware_lifetime_hours, not both"
        )
    if has_direct:
        return _non_negative_float(raw, "hardware_allocation_per_hour", required=True)
    if has_cost != has_life:
        raise ValueError(
            "hardware_cost and hardware_lifetime_hours must be set together"
        )
    if has_cost:
        cost = _non_negative_float(raw, "hardware_cost", required=True)
        hours = _positive_float(raw, "hardware_lifetime_hours", default=None)
        return cost / hours
    return 0.0


def _non_negative_float(
    raw: dict[str, Any], key: str, *, required: bool = False, default: float = 0.0
) -> float:
    val = raw.get(key)
    if val is None:
        if required:
            raise ValueError(f"{key} is required")
        return default
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{key} must be a number")
    result = float(val)
    if result < 0:
        raise ValueError(f"{key} must be >= 0")
    return result


def _positive_float(raw: dict[str, Any], key: str, *, default: float | None) -> float:
    val = raw.get(key)
    if val is None:
        if default is None:
            raise ValueError(f"{key} is required")
        return default
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{key} must be a number")
    result = float(val)
    if result <= 0:
        raise ValueError(f"{key} must be > 0")
    return result


def _parse_gpu_indices(raw: Any) -> tuple[int, ...]:
    if not isinstance(raw, list) or not all(
        isinstance(item, int) and not isinstance(item, bool) and item >= 0
        for item in raw
    ):
        raise ValueError("gpu_indices must be a list of non-negative integers")
    if len(set(raw)) != len(raw):
        raise ValueError("gpu_indices must not contain duplicates")
    return tuple(raw)
