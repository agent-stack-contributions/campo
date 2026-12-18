"""Tests for offline Prior-vs-Posterior `advisory compare` reports."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from control_plane.advisory import cli, compare, priors, scorecard

SCHEMA_PRIORS = priors.SCHEMA


def _variant(
    rank: int,
    variant_id: str,
    score: float,
    cost_usd: float | None,
    **extra: Any,
) -> dict[str, Any]:
    model_id, effort = (
        variant_id.split("@", 1) if "@" in variant_id else (variant_id, "high")
    )
    return {
        "rank": rank,
        "model": extra.get("model", model_id.replace("-", " ").title()),
        "model_id": model_id,
        "variant_id": variant_id,
        "effort": effort,
        "lab": "TestLab",
        "score": score,
        "measured_share": 80.0,
        "cost_usd": cost_usd,
        "speed_tps": 100.0,
        "on_frontier": bool(extra.get("on_frontier", False)),
        "open_weights": bool(extra.get("open_weights", False)),
        "released": "2026-12-01",
    }


def _sample_priors() -> dict[str, Any]:
    variants = [
        _variant(
            1, "gpt-6.3-astra@max", 64.5, 0.09, model="GPT-6.3 Astra", on_frontier=True
        ),
        _variant(
            2,
            "gpt-6.3-astra@high",
            62.1,
            0.045,
            model="GPT-6.3 Astra",
            on_frontier=True,
        ),
        _variant(
            3, "gpt-6.2-astra@max", 60.0, 0.26, model="GPT-6.2 Astra", on_frontier=False
        ),
        _variant(
            4,
            "gemini-4-neon@high",
            60.5,
            0.024,
            model="Gemini 4 Neon",
            on_frontier=True,
        ),
        _variant(
            5,
            "local-ernie@high",
            42.0,
            0.005,
            model="Local Ernie",
            on_frontier=True,
            open_weights=True,
        ),
    ]
    return {
        "schema": SCHEMA_PRIORS,
        "provider": "mypriors",
        "provider_url": "https://mypriors.com",
        "fetched_at": "2026-12-18T12:00:00Z",
        "data_date": "2026-12-18",
        "data_generated_at": "2026-12-18T09:00:00Z",
        "cost_basis": "subscription",
        "released_after": "2025-11-24",
        "mixtures": {
            "engineering": {
                "name": "Campo Engineering",
                "roles": ["engineering"],
                "strictness": 60,
                "builder_url": "https://mypriors.com/builder?i=eng",
                "variants": variants,
                "frontier": [v for v in variants if v["on_frontier"]],
            }
        },
    }


def _scorecard_row(
    name: str | None,
    delivered: int,
    accepted: int,
    wilson_95: list[float] | None,
    fail_rate: float = 0.0,
) -> dict[str, Any]:
    return {
        "name": name,
        "delivered": delivered,
        "accepted": accepted,
        "wilson_95": wilson_95,
        "review_rounds": {"tasks_measured": delivered, "mean": 1.0, "median": 1.0},
        "runs_total": max(1, delivered),
        "failure_or_timeout_rate": fail_rate,
        "tokens": {"input": 1000, "output": 200, "cached": 0},
        "marginal_cost_usd": "0.10",
        "billing_breakdown": {
            "api": "0.10",
            "local_metered": None,
            "subscription": None,
            "unknown": None,
        },
        "cost_per_accepted_usd": "0.02" if accepted else None,
    }


def test_compare_classifies_all_signals_and_pareto_dominance() -> None:
    snap = _sample_priors()
    sc = {
        "schema": scorecard.SCHEMA,
        "as_of": "2026-12-18T12:00:00+00:00",
        "by_identity": [],
        "by_model": [
            _scorecard_row(None, 1, 0, [0.0, 0.79]),
            _scorecard_row("custom/unlisted", 6, 5, [0.43, 0.97]),
            _scorecard_row("openai/gpt-6.3-astra", 4, 4, [0.51, 1.00]),
            _scorecard_row("ernie-alias", 20, 19, [0.76, 0.99], fail_rate=0.05),
            _scorecard_row("gpt-6.2-astra@max", 10, 4, [0.16, 0.68], fail_rate=0.10),
            _scorecard_row("gemini-4-neon@high", 8, 7, [0.53, 0.98], fail_rate=0.05),
        ],
    }

    report = compare.compare(
        snap,
        sc,
        role="engineering",
        model_map={"ernie-alias": "local-ernie@high"},
    )
    assert report["schema"] == compare.SCHEMA
    rows = {
        r["site_model"]: r for r in report["mixtures"]["engineering"]["site_models"]
    }

    assert rows[None]["signal"] == "unattributed"
    assert rows["custom/unlisted"]["signal"] == "unmatched_prior"
    assert rows["openai/gpt-6.3-astra"]["signal"] == "insufficient_site_data"
    assert rows["openai/gpt-6.3-astra"]["prior"]["variant_id"] == "gpt-6.3-astra@max"
    assert rows["ernie-alias"]["signal"] == "outperforming_prior"
    assert rows["gpt-6.2-astra@max"]["signal"] == "underperforming_prior"
    assert [d["variant_id"] for d in rows["gpt-6.2-astra@max"]["dominated_by"]] == [
        "gpt-6.3-astra@max",
        "gpt-6.3-astra@high",
        "gemini-4-neon@high",
    ]
    assert rows["gemini-4-neon@high"]["signal"] == "aligned"
    assert rows["gemini-4-neon@high"]["dominated_by"] == []

    # local-ernie@high was matched via model_map -> active_on_site=True
    frontier = {
        c["variant_id"]: c
        for c in report["mixtures"]["engineering"]["frontier_candidates"]
    }
    assert frontier["local-ernie@high"]["active_on_site"] is True
    assert frontier["gpt-6.3-astra@high"]["active_on_site"] is True


def test_cli_compare_from_bundles_and_scorecard_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snap_path = tmp_path / "priors.json"
    priors.write_snapshot(snap_path, _sample_priors())

    bundles_path = tmp_path / "bundles.json"
    bundles_path.write_text(
        json.dumps(
            [
                {
                    "issue": {"identifier": "TASK-1"},
                    "agents": {
                        "a1": {"campoIdentity": "alice", "campoRole": "engineer"}
                    },
                    "runs": [
                        {
                            "id": "r1",
                            "agentId": "a1",
                            "status": "succeeded",
                            "billingMode": "subscription",
                            "usageJson": {
                                "model": "gemini-4-neon@high",
                                "inputTokens": 10,
                                "outputTokens": 5,
                            },
                        }
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )

    map_path = tmp_path / "map.yml"
    map_path.write_text("custom: gemini-4-neon@high\n", encoding="utf-8")

    cli.main(
        [
            "compare",
            "--priors",
            str(snap_path),
            "--bundles",
            str(bundles_path),
            "--as-of",
            "2026-12-18T12:00:00Z",
            "--role",
            "engineering",
            "--model-map",
            str(map_path),
        ]
    )
    out = capsys.readouterr().out
    assert "gemini-4-neon@high" in out
    assert "Unadopted frontier candidates:" in out

    with pytest.raises(SystemExit) as exc:
        cli.main(
            ["compare", "--priors", str(snap_path), "--bundles", str(bundles_path)]
        )
    assert exc.value.code == 2
