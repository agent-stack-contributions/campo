"""Fetch, cache, and inspect external role-benchmark priors offline."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Never

from control_plane.catalog.pins import REPO_ROOT
from control_plane.clients.http import ClientError, JsonClient
from control_plane.common.yaml_io import read_yaml

SCHEMA = "campo-priors-snapshot/1"
DEFAULT_MIXTURES_PATH = REPO_ROOT / "config" / "catalog" / "role-mixtures.yml"
# 50 variants per mixture captures the full Pareto frontier and leading open-weight
# options while keeping cached snapshots small; Priors enforces an API cap of 200.
DEFAULT_TOP = 50
MAX_TOP = 200
# Remote benchmark queries should complete well within 20s without blocking CLI runs.
REQUEST_TIMEOUT_SECONDS = 20.0
# Default to subscription pricing so benchmark cost-per-task aligns with Campo's
# subscription-backed frontier roles; set default_filters.cost_basis: api in the
# catalog for pay-per-token billing, and confirm settings.costBasis on every reply.
COST_BASES = frozenset({"subscription", "api"})
DEFAULT_COST_BASIS = "subscription"
# Keep every reasoning-effort variant by default so hiring and tiering compare
# capability against subscription cost across effort levels per model.
VARIANTS = frozenset({"all", "best"})
DEFAULT_VARIANTS = "all"

Row = dict[str, Any]
PriorFetcher = Callable[[Row, int], Row]
_PROVIDERS: dict[str, PriorFetcher] = {}


def register_prior_provider(name: str, fetcher: PriorFetcher) -> None:
    """Register a pluggable external benchmark priors provider by slug."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("prior provider name must be a non-empty string")
    _PROVIDERS[name.strip()] = fetcher


def get_prior_provider(name: str) -> PriorFetcher:
    """Return a registered benchmark priors provider or raise ValueError."""
    fetcher = _PROVIDERS.get(name)
    if fetcher is None:
        known = ", ".join(sorted(_PROVIDERS)) or "none"
        raise ValueError(f"unknown prior provider {name!r} (known: {known})")
    return fetcher


def _require_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value.strip()


def _optional_str(value: Any, label: str) -> str | None:
    if value is None:
        return None
    return _require_str(value, label)


def _require_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{label} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} must be finite")
    return number


def _optional_number(
    value: Any, label: str, *, non_negative: bool = False
) -> float | None:
    if value is None:
        return None
    number = _require_number(value, label)
    if non_negative and number < 0:
        raise ValueError(f"{label} must be non-negative")
    return number


def _require_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{label} must be a boolean")
    return value


def _normalize_variant(raw: Any, label: str) -> Row:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be an object")
    rank = raw.get("rank")
    if isinstance(rank, bool) or not isinstance(rank, int) or rank < 1:
        raise ValueError(f"{label}.rank must be a positive integer")
    return {
        "rank": rank,
        "model": _require_str(raw.get("model"), f"{label}.model"),
        "model_id": _require_str(raw.get("modelId"), f"{label}.modelId"),
        "variant_id": _require_str(raw.get("variantId"), f"{label}.variantId"),
        "effort": _require_str(raw.get("effort"), f"{label}.effort"),
        "lab": _require_str(raw.get("lab"), f"{label}.lab"),
        "score": _require_number(raw.get("score"), f"{label}.score"),
        "measured_share": _optional_number(
            raw.get("measuredShare"), f"{label}.measuredShare", non_negative=True
        ),
        "cost_usd": _optional_number(
            raw.get("costUsd"), f"{label}.costUsd", non_negative=True
        ),
        "speed_tps": _optional_number(
            raw.get("speedTps"), f"{label}.speedTps", non_negative=True
        ),
        "on_frontier": _require_bool(raw.get("onFrontier"), f"{label}.onFrontier"),
        "open_weights": _require_bool(raw.get("openWeights"), f"{label}.openWeights"),
        "released": _optional_str(raw.get("released"), f"{label}.released"),
    }


def _frontier_rows(variants: list[Row]) -> list[Row]:
    frontier = [row for row in variants if row["on_frontier"]]
    return sorted(
        frontier,
        key=lambda row: (
            row["cost_usd"] is None,
            row["cost_usd"] if row["cost_usd"] is not None else 0.0,
            -row["score"],
            row["rank"],
        ),
    )


def _load_catalog(path: Path) -> Row:
    data = read_yaml(path)
    if not isinstance(data, dict) or not isinstance(data.get("mixtures"), dict):
        raise ValueError(f"{path}: expected role-mixtures catalog with 'mixtures'")
    return data


def _mypriors_index_payload(mix: Row, filters: Row, cost_basis: str) -> Row:
    payload: Row = {
        "name": _require_str(mix.get("name"), "mixture.name"),
        "weights": mix["weights"],
        "strictness": mix["strictness"],
        "costBasis": cost_basis,
    }
    released_after = filters.get("released_after")
    if released_after:
        payload["releasedAfter"] = released_after
    return payload


def _confirmed_cost_basis(ranked: Any, slug: str, expected: str) -> str:
    settings = ranked.get("settings") if isinstance(ranked, dict) else None
    actual = settings.get("costBasis") if isinstance(settings, dict) else None
    if actual not in COST_BASES:
        raise ValueError(
            f"mypriors rank_models.{slug}.settings.costBasis missing or invalid: {actual!r}"
        )
    if actual != expected:
        raise ValueError(
            f"mypriors rank_models.{slug} returned costBasis={actual!r}, "
            f"expected {expected!r}"
        )
    return str(actual)


def fetch_mypriors(catalog: Row, top: int) -> Row:
    """Fetch normalized role-mixture snapshots from Priors via JsonClient."""
    provider_url = _require_str(catalog.get("provider_url"), "provider_url")
    filters = catalog.get("default_filters") or {}
    if not isinstance(filters, dict):
        raise ValueError("default_filters must be a mapping")
    requested_basis = filters.get("cost_basis", DEFAULT_COST_BASIS)
    if requested_basis not in COST_BASES:
        raise ValueError(
            f"default_filters.cost_basis must be one of {sorted(COST_BASES)}"
        )
    requested_variants = filters.get("variants", DEFAULT_VARIANTS)
    if requested_variants not in VARIANTS:
        raise ValueError(f"default_filters.variants must be one of {sorted(VARIANTS)}")
    client = JsonClient(
        provider_url,
        headers={"User-Agent": "campo-advisory/1.0"},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    status = client.call("/api/tools/data_status", {})
    if not isinstance(status, dict):
        raise ValueError("mypriors data_status response must be an object")

    mixtures_out: dict[str, Row] = {}
    confirmed_basis: str | None = None
    for slug, mix in catalog["mixtures"].items():
        if not isinstance(mix, dict) or not isinstance(mix.get("weights"), dict):
            raise ValueError(f"mixtures.{slug} must define weights")
        ranked = client.call(
            "/api/tools/rank_models",
            {
                "index": _mypriors_index_payload(mix, filters, requested_basis),
                "efforts": requested_variants,
                "top": top,
            },
        )
        confirmed_basis = _confirmed_cost_basis(ranked, str(slug), requested_basis)
        rows_raw = ranked.get("rows") if isinstance(ranked, dict) else None
        if not isinstance(rows_raw, list):
            raise ValueError(f"mypriors rank_models.{slug}.rows must be a list")
        variants = [
            _normalize_variant(row, f"mixtures.{slug}.rows[{idx}]")
            for idx, row in enumerate(rows_raw)
        ]
        mixtures_out[str(slug)] = {
            "name": str(mix["name"]),
            "roles": [str(role) for role in mix["roles"]],
            "strictness": int(mix["strictness"]),
            "builder_url": _require_str(
                mix.get("builder_url"), f"mixtures.{slug}.builder_url"
            ),
            "variants": variants,
            "frontier": _frontier_rows(variants),
        }

    return {
        "schema": SCHEMA,
        "provider": str(catalog.get("provider", "mypriors")),
        "provider_url": provider_url,
        "fetched_at": datetime.now(UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
        "data_date": _optional_str(status.get("date"), "data_status.date"),
        "data_generated_at": _optional_str(
            status.get("generatedAt"), "data_status.generatedAt"
        ),
        "cost_basis": confirmed_basis or requested_basis,
        "released_after": _optional_str(
            filters.get("released_after"), "default_filters.released_after"
        ),
        "mixtures": mixtures_out,
    }


register_prior_provider("mypriors", fetch_mypriors)


def fetch_snapshot(
    *,
    mixtures_path: Path = DEFAULT_MIXTURES_PATH,
    provider: str | None = None,
    top: int = DEFAULT_TOP,
) -> Row:
    """Fetch a priors snapshot for every role mixture in `mixtures_path`."""
    if isinstance(top, bool) or not 1 <= top <= MAX_TOP:
        raise ValueError(f"--top must be an integer between 1 and {MAX_TOP}")
    catalog = _load_catalog(mixtures_path)
    chosen_provider = provider or str(catalog.get("provider", "mypriors"))
    fetcher = get_prior_provider(chosen_provider)
    return fetcher(catalog, top)


def _reject_nonfinite(token: str) -> Never:
    raise ValueError(f"non-finite JSON constant is not allowed: {token}")


def load_snapshot(path: Path) -> Row:
    """Read and validate an offline `campo-priors-snapshot/1` JSON file."""
    data = json.loads(
        path.read_text(encoding="utf-8"), parse_constant=_reject_nonfinite
    )
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise ValueError(f"{path}: expected schema {SCHEMA}")
    mixtures = data.get("mixtures")
    if not isinstance(mixtures, dict) or not mixtures:
        raise ValueError(f"{path}: snapshot must contain non-empty 'mixtures'")
    return data


def write_snapshot(path: Path, snapshot: Row) -> None:
    """Write a snapshot JSON file atomically without leaving partial files."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(snapshot, handle, indent=2, sort_keys=True, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def select_mixtures(snapshot: Row, role: str | None) -> dict[str, Row]:
    """Return all mixtures or filter to mixtures matching a slug or role name."""
    mixtures = snapshot["mixtures"]
    if role is None:
        return dict(mixtures)
    matched = {
        slug: mix
        for slug, mix in mixtures.items()
        if slug == role or role in (mix.get("roles") or ())
    }
    if not matched:
        available = ", ".join(sorted(mixtures))
        raise ValueError(
            f"unknown role or mixture {role!r} (available mixtures: {available})"
        )
    return matched


def render_priors_table(
    snapshot: Row,
    *,
    role: str | None = None,
    frontier_only: bool = False,
    limit: int = 15,
) -> str:
    """Format a plain-text summary of cached role-mixture benchmarks."""
    selected = select_mixtures(snapshot, role)
    lines = [
        (
            f"Campo benchmark priors | {snapshot.get('provider')} "
            f"| data_date={snapshot.get('data_date') or '-'} "
            f"| cost_basis={snapshot.get('cost_basis')}"
        )
    ]
    for slug, mix in selected.items():
        rows = mix["frontier"] if frontier_only else mix["variants"]
        shown = rows[:limit] if limit > 0 else rows
        lines.append("")
        lines.append(
            f"[{slug}] {mix['name']} (roles: {', '.join(mix['roles'])}; "
            f"showing {len(shown)}/{len(rows)})"
        )
        lines.append(
            "  rank  variant_id                        score   cost_usd  tok/s  open  frontier"
        )
        for item in shown:
            cost = "-" if item["cost_usd"] is None else f"${item['cost_usd']:.4f}"
            speed = "-" if item["speed_tps"] is None else f"{item['speed_tps']:.1f}"
            lines.append(
                f"  {item['rank']:>4}  {item['variant_id']:<32}  {item['score']:>5.2f}  "
                f"{cost:>8}  {speed:>5}  {'yes' if item['open_weights'] else 'no':<4}  "
                f"{'*' if item['on_frontier'] else ''}"
            )
    return "\n".join(lines)


class _PriorsParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, f"Campo advisory priors: {message}\n")


def _parser() -> argparse.ArgumentParser:
    parser = _PriorsParser(
        prog="campo advisory priors",
        description="Fetch, cache, and inspect external role benchmark priors.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    fetch_cmd = sub.add_parser("fetch", help="Fetch and cache role-mixture priors")
    fetch_cmd.add_argument("--mixtures", type=Path, default=DEFAULT_MIXTURES_PATH)
    fetch_cmd.add_argument("--provider", default=None)
    fetch_cmd.add_argument("--top", type=int, default=DEFAULT_TOP)
    fetch_cmd.add_argument("--out", type=Path, default=None)
    fetch_cmd.add_argument("--format", choices=("text", "json"), default=None)

    show_cmd = sub.add_parser("show", help="Render an offline cached priors snapshot")
    show_cmd.add_argument("snapshot", type=Path)
    show_cmd.add_argument("--role", default=None)
    show_cmd.add_argument("--frontier-only", action="store_true")
    show_cmd.add_argument("--limit", type=int, default=15)
    show_cmd.add_argument("--format", choices=("text", "json"), default="text")
    return parser


def main(argv: list[str] | None = None) -> None:
    """Entry point for `campo advisory priors`."""
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.subcommand == "fetch":
            snapshot = fetch_snapshot(
                mixtures_path=args.mixtures,
                provider=args.provider,
                top=args.top,
            )
            if args.out is not None:
                write_snapshot(args.out, snapshot)
            fmt = args.format or ("text" if args.out is not None else "json")
            print(
                json.dumps(snapshot, indent=2, sort_keys=True)
                if fmt == "json"
                else render_priors_table(snapshot, limit=10)
            )
            return

        snapshot = load_snapshot(args.snapshot)
        if args.format == "json":
            selected = select_mixtures(snapshot, args.role)
            print(
                json.dumps(snapshot | {"mixtures": selected}, indent=2, sort_keys=True)
            )
            return
        print(
            render_priors_table(
                snapshot,
                role=args.role,
                frontier_only=args.frontier_only,
                limit=args.limit,
            )
        )
    except ClientError as error:
        print(f"Campo advisory priors: {error}", file=sys.stderr)
        raise SystemExit(1) from error
    except (ValueError, OSError) as error:
        print(f"Campo advisory priors: {error}", file=sys.stderr)
        raise SystemExit(2) from error
