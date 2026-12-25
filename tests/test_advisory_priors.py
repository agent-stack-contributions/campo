"""Tests for pluggable external benchmark priors fetching and offline inspection."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from control_plane.advisory import cli, priors
from control_plane.clients.http import ClientError

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = REPO_ROOT / "config" / "schemas" / "priors-snapshot.schema.json"


def _sample_catalog(tmp_path: Path) -> Path:
    path = tmp_path / "mixtures.yml"
    path.write_text(
        """version: 1
provider: mypriors
provider_url: https://mypriors.com
default_filters:
  released_after: "2025-11-24"
  variants: all
  cost_basis: subscription
mixtures:
  engineering:
    name: Campo Engineering
    roles: [engineering]
    strictness: 60
    weights:
      aa-frontiercode-2-0: 100
    builder_url: https://mypriors.com/builder?i=Campo+Engineering
  architecture-review:
    name: Campo Architecture and Review
    roles: [lead, reviewer]
    strictness: 60
    weights:
      aa-hle-diamond: 100
    builder_url: https://mypriors.com/builder?i=Campo+Arch
""",
        encoding="utf-8",
    )
    return path


def _fake_rank_row(
    rank: int,
    variant_id: str,
    score: float,
    cost_usd: float | None,
    **extra: Any,
) -> dict[str, Any]:
    model_id, effort = variant_id.split("@", 1)
    row: dict[str, Any] = {
        "rank": rank,
        "variantId": variant_id,
        "modelId": model_id,
        "model": extra.get("model", model_id.replace("-", " ").title()),
        "effort": effort,
        "lab": extra.get("lab", "TestLab"),
        "score": score,
        "measuredShare": 80,
        "costUsd": cost_usd,
        "speedTps": 100.0,
        "onFrontier": bool(extra.get("on_frontier", False)),
        "openWeights": bool(extra.get("open_weights", False)),
        "released": "2026-12-01",
    }
    return row


def test_fetch_mypriors_normalizes_validates_and_writes_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class FakeClient:
        def __init__(self, origin: str, **kwargs: Any) -> None:
            assert origin == "https://mypriors.com"

        def call(self, path: str, body: Any = None, method: str | None = None) -> Any:
            calls.append((path, dict(body or {})))
            if path == "/api/tools/data_status":
                return {"date": "2026-12-18", "generatedAt": "2026-12-18T09:00:00Z"}
            assert path == "/api/tools/rank_models"
            return {
                "settings": {"costBasis": body["index"]["costBasis"]},
                "rows": [
                    _fake_rank_row(
                        1,
                        "gpt-6.3-astra@high",
                        62.5,
                        0.045,
                        model="GPT-6.3 Astra",
                        lab="OpenAI",
                        on_frontier=True,
                    ),
                    _fake_rank_row(
                        2,
                        "gemini-4-neon@high",
                        60.5,
                        0.0236,
                        model="Gemini 4 Neon",
                        lab="Google",
                        on_frontier=True,
                    ),
                    _fake_rank_row(
                        3,
                        "deepseek-v4.1-flash@max",
                        45.7,
                        None,
                        model="DeepSeek V4.1 Flash",
                        lab="DeepSeek",
                        on_frontier=False,
                        open_weights=True,
                    ),
                ],
            }

    monkeypatch.setattr(priors, "JsonClient", FakeClient)
    catalog_path = _sample_catalog(tmp_path)
    out_path = tmp_path / "priors-snapshot.json"

    cli.main(
        [
            "priors",
            "fetch",
            "--mixtures",
            str(catalog_path),
            "--top",
            "25",
            "--out",
            str(out_path),
        ]
    )

    assert len(calls) == 3
    assert calls[0][0] == "/api/tools/data_status"
    assert calls[1][1]["index"]["releasedAfter"] == "2025-11-24"
    assert calls[1][1]["index"]["costBasis"] == "subscription"
    assert calls[1][1]["efforts"] == "all"
    assert calls[1][1]["top"] == 25

    snapshot = priors.load_snapshot(out_path)
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(snapshot)

    frontier = snapshot["mixtures"]["engineering"]["frontier"]
    assert [row["variant_id"] for row in frontier] == [
        "gemini-4-neon@high",
        "gpt-6.3-astra@high",
    ]


def test_show_filters_by_role_or_mixture_offline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snap_path = tmp_path / "snap.json"
    priors.write_snapshot(
        snap_path,
        {
            "schema": priors.SCHEMA,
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
                    "variants": [
                        {
                            "rank": 1,
                            "model": "GPT-6.3 Astra",
                            "model_id": "gpt-6.3-astra",
                            "variant_id": "gpt-6.3-astra@high",
                            "effort": "high",
                            "lab": "OpenAI",
                            "score": 62.5,
                            "measured_share": 80.0,
                            "cost_usd": 0.045,
                            "speed_tps": 58.0,
                            "on_frontier": True,
                            "open_weights": False,
                            "released": "2026-12-11",
                        },
                        {
                            "rank": 2,
                            "model": "Alt Model",
                            "model_id": "alt-model",
                            "variant_id": "alt-model@low",
                            "effort": "low",
                            "lab": "Acme",
                            "score": 40.0,
                            "measured_share": 80.0,
                            "cost_usd": 0.05,
                            "speed_tps": 50.0,
                            "on_frontier": False,
                            "open_weights": False,
                            "released": "2026-12-01",
                        },
                    ],
                    "frontier": [
                        {
                            "rank": 1,
                            "model": "GPT-6.3 Astra",
                            "model_id": "gpt-6.3-astra",
                            "variant_id": "gpt-6.3-astra@high",
                            "effort": "high",
                            "lab": "OpenAI",
                            "score": 62.5,
                            "measured_share": 80.0,
                            "cost_usd": 0.045,
                            "speed_tps": 58.0,
                            "on_frontier": True,
                            "open_weights": False,
                            "released": "2026-12-11",
                        }
                    ],
                },
                "architecture-review": {
                    "name": "Campo Architecture and Review",
                    "roles": ["lead", "reviewer"],
                    "strictness": 60,
                    "builder_url": "https://mypriors.com/builder?i=arch",
                    "variants": [],
                    "frontier": [],
                },
            },
        },
    )

    cli.main(
        ["priors", "show", str(snap_path), "--role", "reviewer", "--format", "json"]
    )
    shown = json.loads(capsys.readouterr().out)
    assert list(shown["mixtures"]) == ["architecture-review"]

    cli.main(
        ["priors", "show", str(snap_path), "--role", "engineering", "--frontier-only"]
    )
    text_out = capsys.readouterr().out
    assert "gpt-6.3-astra@high" in text_out
    assert "alt-model@low" not in text_out


def test_show_finds_design_and_usability_mixtures_of_shipped_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ranked_weights: dict[str, dict[str, int]] = {}

    class FakeClient:
        def __init__(self, origin: str, **kwargs: Any) -> None:
            pass

        def call(self, path: str, body: Any = None, method: str | None = None) -> Any:
            if path == "/api/tools/data_status":
                return {"date": "2026-12-24"}
            index = body["index"]
            ranked_weights[index["name"]] = index["weights"]
            return {
                "settings": {"costBasis": index["costBasis"]},
                "rows": [_fake_rank_row(1, "some-model@max", 80.0, 0.1)],
            }

    monkeypatch.setattr(priors, "JsonClient", FakeClient)
    snap_path = tmp_path / "snap.json"
    priors.write_snapshot(snap_path, priors.fetch_snapshot(top=5))

    for role, slug, name, benchmark in (
        ("designer", "product-design", "Campo Product Design", "frontier-design"),
        (
            "usability-reviewer",
            "usability-review",
            "Campo Usability Review",
            "roboflow-visual-reasoning",
        ),
    ):
        assert benchmark in ranked_weights[name]
        cli.main(["priors", "show", str(snap_path), "--role", role])
        shown = capsys.readouterr().out
        assert f"[{slug}]" in shown
        assert shown.count("(roles: ") == 1


def test_custom_provider_and_validation_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def custom_fetcher(catalog: dict[str, Any], top: int) -> dict[str, Any]:
        return {
            "schema": priors.SCHEMA,
            "provider": "custom-test",
            "provider_url": "https://example.invalid",
            "fetched_at": "2026-12-18T12:00:00Z",
            "data_date": None,
            "data_generated_at": None,
            "cost_basis": "api",
            "released_after": None,
            "mixtures": {
                "custom": {
                    "name": "Custom",
                    "roles": ["engineering"],
                    "strictness": 50,
                    "builder_url": "https://example.invalid",
                    "variants": [],
                    "frontier": [],
                }
            },
        }

    priors.register_prior_provider("custom-test", custom_fetcher)
    snap = priors.fetch_snapshot(
        mixtures_path=_sample_catalog(tmp_path), provider="custom-test", top=10
    )
    assert snap["provider"] == "custom-test"

    with pytest.raises(ValueError, match="between 1 and 200"):
        priors.fetch_snapshot(top=201)

    with pytest.raises(ValueError, match="unknown prior provider"):
        priors.fetch_snapshot(provider="no-such-provider")

    bad_file = tmp_path / "bad.json"
    bad_file.write_text(
        '{"schema": "campo-priors-snapshot/1", "x": NaN}', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="non-finite"):
        priors.load_snapshot(bad_file)

    class MismatchClient:
        def __init__(self, origin: str, **kwargs: Any) -> None:
            pass

        def call(self, path: str, body: Any = None, method: str | None = None) -> Any:
            if path == "/api/tools/data_status":
                return {"date": "2026-12-18"}
            return {"settings": {"costBasis": "api"}, "rows": []}

    monkeypatch.setattr(priors, "JsonClient", MismatchClient)
    with pytest.raises(ValueError, match="returned costBasis='api'"):
        priors.fetch_snapshot(mixtures_path=_sample_catalog(tmp_path), top=5)

    class FailingClient:
        def __init__(self, origin: str, **kwargs: Any) -> None:
            pass

        def call(self, path: str, body: Any = None, method: str | None = None) -> Any:
            raise ClientError("POST", path, 503)

    monkeypatch.setattr(priors, "JsonClient", FailingClient)
    with pytest.raises(SystemExit) as exc:
        cli.main(["priors", "fetch", "--mixtures", str(_sample_catalog(tmp_path))])
    assert exc.value.code == 1


def test_fetch_mypriors_honors_variants_filter_and_rejects_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    efforts_seen: list[str] = []

    class FakeClient:
        def __init__(self, origin: str, **kwargs: Any) -> None:
            pass

        def call(self, path: str, body: Any = None, method: str | None = None) -> Any:
            if path == "/api/tools/data_status":
                return {"date": "2026-12-25"}
            efforts_seen.append(body["efforts"])
            return {"settings": {"costBasis": body["index"]["costBasis"]}, "rows": []}

    monkeypatch.setattr(priors, "JsonClient", FakeClient)
    best_path = _sample_catalog(tmp_path)
    best_path.write_text(
        best_path.read_text(encoding="utf-8").replace(
            "variants: all", "variants: best"
        ),
        encoding="utf-8",
    )
    priors.fetch_snapshot(mixtures_path=best_path, top=5)
    assert efforts_seen == ["best", "best"]

    bad_path = tmp_path / "bad-variants.yml"
    bad_path.write_text(
        best_path.read_text(encoding="utf-8").replace(
            "variants: best", "variants: invalid"
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=r"default_filters\.variants"):
        priors.fetch_snapshot(mixtures_path=bad_path, top=5)
