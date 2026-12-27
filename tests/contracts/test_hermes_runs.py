"""Check the Hermes producer against the Paperclip wire contract."""

import json
import os
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from tests.conftest import REPO_ROOT, Hermetic
from tests.contracts.hermes_source import (
    apply_series,
    overlay,
    require_revision,
    series_for,
    touched_paths,
)

SCHEMA = REPO_ROOT / "tests/fixtures/contracts/hermes-runs/usage.schema.json"
PROBE = Path(__file__).with_name("hermes_probe.py")
CODEX_STOP_PROBE = Path(__file__).with_name("hermes_codex_stop_probe.py")
CODEX_STOP_REGRESSION_PROBE = Path(__file__).with_name(
    "hermes_codex_stop_regression_probe.py"
)


@pytest.fixture(scope="module")
def source() -> Path:
    """Require the image source in campo/check; allow other hosts to opt in."""
    chosen = os.environ.get("CAMPO_HERMES_SOURCE")
    # campo-check sets this to its scratch checkout, even on worker hosts.
    in_check = os.environ.get("MISE_OFFLINE") == "1" and os.environ.get(
        "MISE_TRUSTED_CONFIG_PATHS"
    ) == str(REPO_ROOT)
    required = os.environ.get("CAMPO_REQUIRE", "").split(",")
    if not (chosen or in_check or {"hermes", "all"}.intersection(required)):
        pytest.skip("Set CAMPO_HERMES_SOURCE to the clean pinned Hermes tree")
    tree = Path(chosen or "/opt/hermes").resolve()
    require_revision(tree)
    return tree


def patched(hermetic: Hermetic, source: Path, variant: str) -> Path:
    """Start each variant from the same unpatched input."""
    patches = series_for(variant)
    target = hermetic.root / variant
    overlay(source, target, touched_paths(patches))
    apply_series(hermetic, target, patches)
    return target


@pytest.mark.parametrize("variant", ["baseline", "managed"])
def test_hermes_patch_series_applies(
    hermetic: Hermetic, source: Path, variant: str
) -> None:
    patched(hermetic, source, variant)


@pytest.fixture(scope="module")
def replies(tmp_path_factory: pytest.TempPathFactory, source: Path) -> dict[str, Any]:
    """Run the producer once and use its JSON HTTP replies in every assertion."""
    hermetic = Hermetic(
        tmp_path_factory.mktemp("hermes-wire"), tmp_path_factory.mktemp("scratch")
    )
    target = patched(hermetic, source, "baseline")
    python = source / ".venv/bin/python"
    assert python.is_file(), f"Missing Hermes interpreter: {python}"
    result = hermetic.run(
        [str(python), "-I", "-B", str(PROBE), str(target)],
        env={"HERMES_HOME": str(hermetic.root / "home")},
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return dict(json.loads(result.stdout))


@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("priced", "completed"),
        ("continued", "completed"),
        ("unpriced", "completed"),
        ("failed", "failed"),
        ("cancelled", "cancelled"),
    ],
)
def test_run_lifecycle(replies: dict[str, Any], case: str, status: str) -> None:
    reply = replies[case]
    assert reply["admission"] == 202
    assert reply["states"] == ["queued", "running", status]
    assert reply["http"] == 200
    body = reply["body"]
    assert body["run_id"] == "run-contract"
    assert body["status"] == status
    assert body["last_event"] == f"run.{status}"
    assert body["completed"] is (status == "completed")
    assert body["interrupted"] is (status == "cancelled")
    if status != "completed":
        assert "usage" not in body
        assert "output" not in body
    if status == "failed":
        assert body["error"] == "provider refused"


def test_unknown_run_has_structured_error(replies: dict[str, Any]) -> None:
    reply = replies["priced"]
    assert reply["missing_http"] == 404
    assert reply["missing_body"]["error"]["code"] == "run_not_found"


def paperclip_usage(usage: dict[str, Any]) -> tuple[object, ...]:
    """Model the adapter reads until Step C can call its real parser offline."""
    # execute.ts parseCostUsd uses cost_usd or costUsd, not estimated_cost_usd.
    # parseUsage's cache patches subtract reads from input but keep writes in it.
    runtime = usage["runtime"]
    return (
        usage["input_tokens"] - usage["cache_read_tokens"],
        usage["output_tokens"],
        usage["cache_read_tokens"],
        usage["cache_write_tokens"],
        runtime["provider"],
        runtime["model"],
        usage.get("cost_usd", usage.get("costUsd")),
    )


@pytest.mark.parametrize(
    ("case", "counts", "cost", "output"),
    [
        ("priced", (80, 17, 40, 30), 0.125, "first reply"),
        ("continued", (50, 9, 10, 5), 0.0625, "second reply"),
        ("unpriced", (14, 3, 0, 0), None, "third reply"),
    ],
)
def test_usage_matches_paperclip(
    replies: dict[str, Any],
    case: str,
    counts: tuple[int, ...],
    cost: float | None,
    output: str,
) -> None:
    body = replies[case]["body"]
    assert body["output"] == output
    usage = body["usage"]
    # Check cost before the schema so the INT-005 failure names the consumer.
    assert paperclip_usage(usage)[-1] == cost, (
        "Paperclip cost must be the current run's cost_usd"
    )
    assert paperclip_usage(usage)[:-1] == (*counts, "anthropic", "served-model")
    assert usage["total_tokens"] == sum(counts[:3])
    assert usage["runtime"] == body["runtime"]
    assert usage["cost_status"] == "estimated"
    assert usage["cost_source"] == "provider"
    if cost is None:
        assert {"cost_usd", "costUsd", "estimated_cost_usd"}.isdisjoint(usage)
    else:
        assert usage["estimated_cost_usd"] == cost
    Draft202012Validator(json.loads(SCHEMA.read_text())).validate(usage)


def test_codex_stop_kills_only_stopped_run_process_tree(
    hermetic: Hermetic, source: Path
) -> None:
    """A stop reaps its own detached child, never another run's child."""
    target = patched(hermetic, source, "baseline")
    python = source / ".venv/bin/python"
    assert python.is_file(), f"Missing Hermes interpreter: {python}"
    result = hermetic.run(
        [
            str(python),
            "-I",
            "-B",
            str(CODEX_STOP_PROBE),
            str(target),
            str(hermetic.root / "codex-stop-work"),
        ],
        timeout=90,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["stopped_child_gone"] is True
    assert payload["stopped_detached_child_gone"] is True
    assert payload["other_child_alive"] is True
    assert payload["other_detached_child_alive"] is True
    assert payload["errors"] == []


@pytest.mark.parametrize("case", ["late", "deadline", "followup"])
def test_codex_stop_interrupt_regressions(
    hermetic: Hermetic, source: Path, case: str
) -> None:
    """Interrupt snapshots and follow-up turns retain their process invariants."""
    target = patched(hermetic, source, "baseline")
    python = source / ".venv/bin/python"
    assert python.is_file(), f"Missing Hermes interpreter: {python}"
    result = hermetic.run(
        [
            str(python),
            "-I",
            "-B",
            str(CODEX_STOP_REGRESSION_PROBE),
            str(target),
            str(hermetic.root / f"codex-stop-{case}"),
            case,
        ],
        timeout=90,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["case"] == case
    if case == "followup":
        assert payload["fresh_thread"] is True
        assert payload["history_seeded"] is True
        assert payload["stopped_child_gone"] is True
    else:
        assert payload["child_gone"] is True


def test_search_tool_round_wiring(replies: dict[str, Any]) -> None:
    rounds = replies["rounds"]
    tag = "</untrusted_tool_result>"
    assert "search result" in rounds[38]["content"]
    assert tag in rounds[38]["content"]
    assert "[Web searches used:" not in rounds[38]["content"]
    before_39, after_39 = rounds[39]["content"].split(tag, 1)
    assert "search result" in before_39
    assert "[Web searches used: 40/50" not in before_39
    assert "[Web searches used: 40/50" in after_39
    before_49, after_49 = rounds[49]["content"].split(tag, 1)
    assert "[Web searches used: 50/50" not in before_49
    assert "[Web searches used: 50/50" in after_49
    assert [r["action"] for r in rounds[50:]] == ["continue"] * 3 + ["break"]
    assert all("Do not search another way" in r["content"] for r in rounds[50:])
    assert rounds[-1]["reason"] == "guardrail_halt"
    assert rounds[-1]["reply"].startswith("I stopped retrying")


def test_search_warning_at_40_of_50(replies: dict[str, Any]) -> None:
    warning = replies["search"]["warning"]
    assert "40/50" in warning
    assert "Synthesize and save" in warning


def test_parallel_search_cap_refuses_without_halt(replies: dict[str, Any]) -> None:
    assert replies["search"]["refused"] == 8
    assert "Do not search another way" in replies["search"]["message"]
    body = replies["synthesis"]["body"]
    assert body["status"] == "completed"
    assert body["output"] == "Saved findings"


def test_search_halts_on_third_extra_round(replies: dict[str, Any]) -> None:
    assert replies["search"]["retries"] == ["refuse", "refuse", "block"]
    assert replies["search"]["second_retries"] == ["refuse", "refuse", "block"]


def test_v1_runs_guardrail_failed_with_usage(replies: dict[str, Any]) -> None:
    reply = replies["halt"]
    assert reply["states"] == ["queued", "running", "failed"]
    assert reply["body"]["status"] == "failed"
    assert reply["terminal"]["event"] == "run.failed"
    for wire in (reply["body"], reply["terminal"]):
        assert wire["completed"] is False
        assert wire["error"] == "guardrail_halt: loop_web_search_cap (count=50)"
        assert wire["turn_exit_reason"] == "guardrail_halt"
        assert wire["usage"]["cost_usd"] == 0.125
        assert wire["usage"]["output_tokens"] == 7
