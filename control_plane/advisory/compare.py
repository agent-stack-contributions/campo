"""Compare offline site scorecards (posterior) against external role priors."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Never

from control_plane import identity_score
from control_plane.advisory.priors import load_snapshot, select_mixtures
from control_plane.advisory.scorecard import SCHEMA as SCORECARD_SCHEMA
from control_plane.advisory.scorecard import aggregate as aggregate_scorecard
from control_plane.common.yaml_io import read_yaml

SCHEMA = "campo-advisory-compare/1"
# Below this Wilson lower bound gap, models beating their public rank look genuinely
# effective on our harness (>=75% lower bound, >=10 prior points below top variant).
OUTPERFORM_WILSON_LOW = 0.75
OUTPERFORM_PRIOR_GAP = 10.0
# Flag top-tier prior models (within 5 points of role leader) whose Wilson upper
# bound drops under 70% or whose run failure/timeout rate reaches 30%.
UNDERPERFORM_WILSON_HIGH = 0.70
UNDERPERFORM_PRIOR_GAP = 5.0
UNDERPERFORM_FAILURE_RATE = 0.30
# Cap Pareto upgrade suggestions per site model so summary output stays readable.
MAX_DOMINATED_BY = 3

Row = dict[str, Any]


def _slug(value: str) -> str:
    return value.strip().lower().replace("_", "-").replace(" ", "-")


def _strip_provider(value: str) -> str:
    cleaned = value.strip()
    if "/" in cleaned:
        _, cleaned = cleaned.rsplit("/", 1)
    return _slug(cleaned)


def _best_for_model(candidates: list[Row]) -> Row | None:
    if not candidates:
        return None
    return max(candidates, key=lambda row: (float(row["score"]), -int(row["rank"])))


def _match_by_target(target: str, variants: list[Row]) -> Row | None:
    norm = _slug(target)
    for row in variants:
        if _slug(row["variant_id"]) == norm:
            return row
    bare = _strip_provider(target)
    matched_ids = {
        row["model_id"]
        for row in variants
        if _slug(row["model_id"]) == bare or _slug(row["model"]) == bare
    }
    if len(matched_ids) != 1:
        return None
    chosen_id = next(iter(matched_ids))
    return _best_for_model([row for row in variants if row["model_id"] == chosen_id])


def match_prior_variant(
    site_model: str,
    variants: list[Row],
    model_map: Mapping[str, str] | None = None,
) -> Row | None:
    """Match a site `usageJson.model` string to a prior variant without guessing."""
    if model_map and site_model in model_map:
        return _match_by_target(model_map[site_model], variants)
    candidates = [_slug(site_model), _strip_provider(site_model)]
    for candidate in candidates:
        for row in variants:
            if _slug(row["variant_id"]) == candidate:
                return row
    return _match_by_target(site_model, variants)


def _compact_prior(variant: Row) -> Row:
    return {
        "variant_id": variant["variant_id"],
        "model_id": variant["model_id"],
        "score": variant["score"],
        "cost_usd": variant["cost_usd"],
        "speed_tps": variant["speed_tps"],
        "open_weights": variant["open_weights"],
    }


def find_dominated_by(prior_variant: Row | None, frontier: list[Row]) -> list[Row]:
    """Return frontier alternatives scoring higher at equal or lower cost per task."""
    if prior_variant is None or prior_variant["cost_usd"] is None:
        return []
    better = [
        cand
        for cand in frontier
        if cand["variant_id"] != prior_variant["variant_id"]
        and cand["score"] > prior_variant["score"]
        and cand["cost_usd"] is not None
        and cand["cost_usd"] <= prior_variant["cost_usd"]
    ]
    better.sort(key=lambda row: (-row["score"], row["cost_usd"], row["variant_id"]))
    return [_compact_prior(row) for row in better[:MAX_DOMINATED_BY]]


def classify_signal(
    site_row: Row, prior_variant: Row | None, top_score: float | None
) -> str:
    """Classify site performance relative to a role mixture's prior ranking."""
    if site_row["name"] is None:
        return "unattributed"
    if prior_variant is None:
        return "unmatched_prior"
    wilson = site_row.get("wilson_95")
    if site_row["delivered"] < identity_score.MIN_SAMPLES or wilson is None:
        return "insufficient_site_data"
    low, high = float(wilson[0]), float(wilson[1])
    fail_rate = site_row.get("failure_or_timeout_rate")
    if top_score is not None:
        gap = top_score - float(prior_variant["score"])
        if gap >= OUTPERFORM_PRIOR_GAP and low >= OUTPERFORM_WILSON_LOW:
            return "outperforming_prior"
        if gap <= UNDERPERFORM_PRIOR_GAP and (
            high < UNDERPERFORM_WILSON_HIGH
            or (fail_rate is not None and fail_rate >= UNDERPERFORM_FAILURE_RATE)
        ):
            return "underperforming_prior"
    elif fail_rate is not None and fail_rate >= UNDERPERFORM_FAILURE_RATE:
        return "underperforming_prior"
    return "aligned"


def _compare_mixture(
    mix: Row,
    by_model: list[Row],
    model_map: Mapping[str, str] | None,
) -> Row:
    variants: list[Row] = list(mix["variants"])
    frontier: list[Row] = list(mix["frontier"])
    top_score = max((float(row["score"]) for row in variants), default=None)

    site_rows: list[Row] = []
    matched_models: set[str] = set()
    for row in by_model:
        name = row["name"]
        prior = None if name is None else match_prior_variant(name, variants, model_map)
        if prior is not None:
            matched_models.add(prior["model_id"])
        delivered = int(row["delivered"])
        accepted = int(row["accepted"])
        clean_rate = round(accepted / delivered, 4) if delivered > 0 else None
        site_rows.append(
            {
                "site_model": name,
                "delivered": delivered,
                "accepted": accepted,
                "clean_rate": clean_rate,
                "wilson_95": row.get("wilson_95"),
                "failure_or_timeout_rate": row.get("failure_or_timeout_rate"),
                "marginal_cost_usd": row.get("marginal_cost_usd"),
                "cost_per_accepted_usd": row.get("cost_per_accepted_usd"),
                "prior": None
                if prior is None
                else _compact_prior(prior) | {"rank": prior["rank"]},
                "dominated_by": find_dominated_by(prior, frontier),
                "signal": classify_signal(row, prior, top_score),
            }
        )

    candidates = [
        _compact_prior(cand)
        | {"rank": cand["rank"], "active_on_site": cand["model_id"] in matched_models}
        for cand in frontier
    ]
    return {
        "name": mix["name"],
        "roles": list(mix["roles"]),
        "top_prior_score": top_score,
        "site_models": site_rows,
        "frontier_candidates": candidates,
    }


def compare(
    priors_snapshot: Row,
    scorecard_data: Row,
    *,
    role: str | None = None,
    model_map: Mapping[str, str] | None = None,
) -> Row:
    """Join cached external benchmark priors against a Campo site scorecard."""
    if scorecard_data.get("schema") != SCORECARD_SCHEMA:
        raise ValueError(f"expected scorecard schema {SCORECARD_SCHEMA}")
    by_model = scorecard_data.get("by_model")
    if not isinstance(by_model, list):
        raise ValueError("scorecard 'by_model' must be a list")
    selected = select_mixtures(priors_snapshot, role)
    mixtures = {
        slug: _compare_mixture(mix, by_model, model_map)
        for slug, mix in selected.items()
    }
    return {
        "schema": SCHEMA,
        "priors_fetched_at": priors_snapshot.get("fetched_at"),
        "priors_data_date": priors_snapshot.get("data_date"),
        "cost_basis": priors_snapshot.get("cost_basis"),
        "scorecard_as_of": scorecard_data.get("as_of"),
        "min_samples": identity_score.MIN_SAMPLES,
        "mixtures": mixtures,
    }


def render_comparison(report: Row) -> str:
    """Format a plain-text Prior-vs-Posterior advisory comparison report."""
    lines = [
        (
            f"Campo advisory compare | priors={report.get('priors_data_date') or '-'} "
            f"| scorecard_as_of={report.get('scorecard_as_of')} "
            f"| cost_basis={report.get('cost_basis')}"
        )
    ]
    for slug, mix in report["mixtures"].items():
        lines.append("")
        lines.append(
            f"[{slug}] {mix['name']} (roles: {', '.join(mix['roles'])}; "
            f"min_samples={report['min_samples']})"
        )
        lines.append(
            "  site_model              acc/del  wilson_95      prior_rank  prior_score  "
            "signal                  dominated_by"
        )
        for row in mix["site_models"]:
            label = row["site_model"] or "[unattributed]"
            wilson = row["wilson_95"]
            w_text = f"[{wilson[0]:.3f},{wilson[1]:.3f}]" if wilson else "-"
            prior = row["prior"]
            p_rank = "-" if prior is None else f"#{prior['rank']}"
            p_score = "-" if prior is None else f"{prior['score']:.2f}"
            dom = ", ".join(item["variant_id"] for item in row["dominated_by"]) or "-"
            lines.append(
                f"  {label:<22}  {row['accepted']:>3}/{row['delivered']:<3}  "
                f"{w_text:<13}  {p_rank:<10}  {p_score:<11}  "
                f"{row['signal']:<22}  {dom}"
            )
        unadopted = [
            cand for cand in mix["frontier_candidates"] if not cand["active_on_site"]
        ]
        if unadopted:
            lines.append("  Unadopted frontier candidates:")
            for cand in unadopted[:5]:
                cost = "-" if cand["cost_usd"] is None else f"${cand['cost_usd']:.4f}"
                lines.append(
                    f"    #{cand['rank']} {cand['variant_id']} "
                    f"(score={cand['score']:.2f}, cost={cost}, "
                    f"open={'yes' if cand['open_weights'] else 'no'})"
                )
    return "\n".join(lines)


def _load_model_map(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    raw = (
        read_yaml(path)
        if path.suffix in (".yml", ".yaml")
        else json.loads(path.read_text(encoding="utf-8"))
    )
    if not isinstance(raw, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw.items()
    ):
        raise ValueError(f"{path}: model map must map string site models to prior IDs")
    return raw


class _CompareParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, f"Campo advisory compare: {message}\n")


def _parser() -> argparse.ArgumentParser:
    parser = _CompareParser(
        prog="campo advisory compare",
        description="Compare cached role benchmark priors against a site scorecard.",
    )
    parser.add_argument("--priors", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--scorecard", type=Path)
    source.add_argument("--bundles", type=Path)
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--role", default=None)
    parser.add_argument("--model-map", type=Path, default=None)
    parser.add_argument("--format", choices=("text", "json"), default="text")
    return parser


def main(argv: list[str] | None = None) -> None:
    """Entry point for `campo advisory compare`."""
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        priors_snapshot = load_snapshot(args.priors)
        if args.scorecard is not None:
            scorecard_data = json.loads(args.scorecard.read_text(encoding="utf-8"))
        else:
            if not args.as_of:
                raise ValueError("--as-of is required when using --bundles")
            moment = identity_score.timestamp(args.as_of)
            if moment is None:
                raise ValueError("--as-of must be an RFC 3339 UTC timestamp")
            bundles = json.loads(args.bundles.read_text(encoding="utf-8"))
            scorecard_data = aggregate_scorecard(bundles, as_of=moment)
        model_map = _load_model_map(args.model_map)
        report = compare(
            priors_snapshot, scorecard_data, role=args.role, model_map=model_map
        )
        print(
            json.dumps(report, indent=2, sort_keys=True)
            if args.format == "json"
            else render_comparison(report)
        )
    except (ValueError, OSError) as error:
        print(f"Campo advisory compare: {error}", file=sys.stderr)
        raise SystemExit(2) from error
