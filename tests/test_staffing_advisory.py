"""Check evidence attribution, advisory decisions, and the read-only CLI."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from control_plane.advisory.fixture_input import SETUP_FIELDS, epoch, project
from control_plane.advisory.report import (
    Window,
    candidate,
    decide,
    report,
    setup_roster,
    trace_attempt,
)

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "tests/fixtures/advisory/staffing-advisory-fixture.json"


def demo():
    return json.loads(DEMO.read_text())


def view(data):
    return report(project(data))["FIXTURE"]


def sample(result, ref):
    return next(row for row in result["samples"] if row["id"] == ref)


def invoke(*args, checkout=ROOT):
    return subprocess.run(  # noqa: S603 -- fixed local Campo entrypoint
        [
            sys.executable,
            "-S",
            str(checkout / "campo"),
            "advisory",
            "staffing",
            *map(str, args),
        ],
        cwd=checkout,
        env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        check=False,
    )


def test_t01_exact_execution_and_review():
    data = demo()
    second = data["attempts"][1]
    data["checks"][2]["tested"] = "rev-1"
    data["checks"][3]["pr"] = "pr-2"
    data["reviews"][1]["actor"] = "actor-1"
    failed, retried = sample(view(data), "task-1")["attempts"]
    assert [r["state"] for r in failed["checks"]] == ["failed", "passed"]
    assert failed["reviews"][0]["independent"]
    assert [r["state"] for r in retried["checks"]] == ["not_observed", "not_observed"]
    assert not retried["reviews"][0]["independent"]
    for state in ("skipped", "canceled", "passed"):
        data["checks"][2].update(tested="rev-2", state=state)
        execution = trace_attempt(
            project(data), second, epoch(data["manifest"]["captured_at"])
        )["checks"][0]
        assert execution["state"] == state
        assert execution["executions"][0]["id"] == "check-3"
    assert sample(view(data), "task-1")["gaps"]


def test_t02_rosters_and_intended_setup():
    data = demo()
    result = view(data)
    assert [r["finalized"] for r in result["decisions"]["setup"]["candidates"]] == [
        2,
        1,
    ]
    assert [r["finalized"] for r in result["decisions"]["agent"]["candidates"]] == [
        1,
        1,
    ]
    assert sample(result, "task-3")["agent"] is None
    assert sample(result, "task-3")["attempts"][0]["agent"] == "actor-1"
    original = data["setups"][0]
    window = Window.ending_at(data["manifest"]["captured_at"])
    for field in SETUP_FIELDS:
        copy = dict(reversed(list(original.items()))) | {"id": "setup-2"}
        assert setup_roster([copy, original], window)["setup-2"] == "setup-1"
        copy[field] = field + "-2"
        assert setup_roster([copy, original], window)["setup-2"] == "setup-2"
    data["setups"][1]["approved"] = False
    data["tasks"][1]["bucket"] = "other"
    assert view(data)["counts"] == {
        "ambiguous": 2,
        "out_of_bucket": 1,
        "out_of_window": 0,
        "open": 1,
    }


def test_t03_lineage_replays_and_missing_metrics():
    data = demo()
    original = report(project(data))
    first = sample(original["FIXTURE"], "task-1")
    assert (first["retries"], first["elapsed_seconds"], first["review_rounds"]) == (
        1,
        21600,
        2,
    )
    assert (
        first["attempts"][1]["run"]
        == original["FIXTURE"]["costs"]["paid_usage"]["receipts"][0]["runs"][0]
    )
    assert sample(original["FIXTURE"], "task-4")["elapsed_seconds"] is None
    assert sample(original["FIXTURE"], "task-5")["setup"] is None
    for key in ("tasks", "attempts", "checks", "reviews", "costs"):
        data[key].append(data[key][0])
        data[key].reverse()
    assert report(project(data)) == original
    data["checks"].append(data["checks"][0] | {"state": "canceled"})
    with pytest.raises(ValueError, match="invalid_fixture"):
        project(data)
    data = demo()
    data["attempts"][1]["end"] = data["manifest"]["captured_at"]
    data["attempts"][6]["task"] = "task-6"
    partial = view(data)
    assert sample(partial, "task-1")["retries"] is None
    assert sample(partial, "task-1")["elapsed_seconds"] is None
    assert (
        "conflicting_or_dangling_run_lineage"
        in partial["decisions"]["setup"]["reasons"]
    )


def test_t03_shared_run_invalidates_every_claiming_task():
    data = demo()
    data["attempts"][2]["run"] = "run-2"
    result = view(data)
    for ref, outcome in (("task-1", "accepted"), ("task-2", "rejected")):
        row = sample(result, ref)
        assert row["outcome"] == outcome
        assert "conflicting_run_lineage" in row["gaps"]
        for field in ("setup", "agent", "retries", "review_rounds", "elapsed_seconds"):
            assert row[field] is None
    assert result["counts"]["ambiguous"] == 3
    assert result["costs"]["paid_usage"]["available_receipt_count"] == 0


def test_t01_shared_pr_head_cannot_qualify_two_distinct_tasks():
    data = demo()
    data["tasks"][1]["outcome"] = "accepted"
    data["attempts"][2].update(pr="pr-1", head="rev-2")
    result = view(data)
    for ref in ("task-1", "task-2"):
        row = sample(result, ref)
        assert row["outcome"] == "accepted"
        assert not row["verified_accepted"]
        assert "conflicting_revision_ownership" in row["gaps"]
        assert row["review_rounds"] is None
        assert row["elapsed_seconds"] == 21600
        final = row["attempts"][-1]
        assert final["reviews"] == []
        assert all(not check["executions"] for check in final["checks"])
    setup = result["decisions"]["setup"]["candidates"][0]
    assert (setup["observed_accepted"], setup["accepted"], setup["finalized"]) == (
        2,
        0,
        2,
    )
    assert setup["wilson_95"] is None
    assert sample(result, "task-3")["verified_accepted"]

    # The same revision in another pull request has its own check and review set.
    data["attempts"][2]["pr"] = "pr-2"
    for row in (*data["checks"], *data["reviews"]):
        if row["pr"] == "pr-2":
            row["head"] = "rev-2"
            if "tested" in row:
                row.update(tested="rev-2", state="passed")
            else:
                row["state"] = "approved"
    result = view(data)
    assert all(sample(result, ref)["verified_accepted"] for ref in ("task-1", "task-2"))


def test_t05_unverified_acceptance_keeps_observed_outcome_and_denominator():
    data = demo()
    data["reviews"] = [row for row in data["reviews"] if row["id"] != "review-2"]
    result = view(data)
    row = sample(result, "task-1")
    assert row["outcome"] == "accepted"
    assert "final_review_missing_or_inconsistent" in row["gaps"]
    assert not row["verified_accepted"]
    for choice, finalized in (("setup", 2), ("agent", 1)):
        decision = result["decisions"][choice]
        first = decision["candidates"][0]
        assert (first["observed_accepted"], first["accepted"], first["finalized"]) == (
            1,
            0,
            finalized,
        )
        assert first["unsuccessful"] == finalized - 1
        assert first["wilson_95"] is None
        assert decision["recommendation"] is None


@pytest.mark.parametrize("after_terminal", [False, True])
def test_t06_receipt_must_cover_a_chronologically_valid_attempt(after_terminal):
    data = demo()
    data["attempts"][2].update(
        start="2026-12-04T14:10:00Z" if after_terminal else "2026-12-04T13:10:00Z",
        end="2026-12-04T14:20:00Z" if after_terminal else "2026-12-04T13:20:00Z",
    )
    data["costs"][0]["runs"] = ["run-3"]
    result = view(data)
    row = sample(result, "task-2")
    assert (row["elapsed_seconds"] is None) == after_terminal
    panel = result["costs"]["paid_usage"]
    assert panel["available_receipt_count"] == 0
    assert panel["receipts"][0]["status"] == "unattributed"
    data["costs"][0].update(
        end="2026-12-04T14:20:00Z", at=data["manifest"]["captured_at"]
    )
    assert view(data)["costs"]["paid_usage"]["available_receipt_count"] == int(
        not after_terminal
    )


@pytest.mark.parametrize(
    "field", ["prompt", "response", "memory", "workspace", "alias"]
)
def test_t04_privacy_markers(tmp_path, field):
    data = demo()
    path = tmp_path / "private-path-marker.json"
    data["attempts"][0][field] = {"url": "secret-marker", "encoded": "c2VjcmV0"}
    path.write_text(json.dumps(data))
    error = invoke("--fixture", path, "--format", "json")
    assert (error.returncode, error.stdout, error.stderr) == (
        2,
        "",
        "Campo advisory: invalid_fixture\n",
    )
    data = demo()
    data["attempts"][0]["id"] = "attempt-99"
    path.write_text(json.dumps(data))
    assert invoke("--fixture", path).stderr == error.stderr
    assert "attempt-1" in invoke("--fixture", DEMO).stdout
    assert (
        invoke("--private-path-marker").stderr == "Campo advisory: invalid_arguments\n"
    )
    assert (
        invoke("--fixture", path.with_suffix(".missing")).stderr
        == "Campo advisory: fixture_unavailable\n"
    )


def test_t05_policy_and_class_isolation():
    data = demo()
    data["tasks"][0]["terminal"] = "2026-09-05T14:25:00Z"
    data["tasks"][0]["start"] = "2026-09-04T14:25:00Z"
    assert view(data)["counts"]["out_of_window"] == 0
    data["tasks"][0]["terminal"] = "2026-09-05T14:24:59Z"
    assert view(data)["counts"]["out_of_window"] == 1
    for kind in ("MEASURED", "PUBLIC"):
        data["manifest"]["class"] = kind
        with pytest.raises(ValueError, match="invalid_fixture"):
            project(data)
    assert report()["MEASURED"] == report(project(demo()))["MEASURED"]
    assert report()["PUBLIC"]["status"] == "unavailable"
    accepted = {
        "id": "isolated",
        "outcome": "accepted",
        "verified_accepted": True,
        "gaps": [],
        "retries": 1,
        "elapsed_seconds": 1,
    }
    rejected = accepted | {"outcome": "rejected", "verified_accepted": False}
    a = candidate("a", [accepted] * 5)
    b = candidate("b", [accepted] * 5 + [rejected] * 30)
    assert b["finalized"] == 35
    assert decide([a, b], [], measured=True)["recommendation"] == "a"
    assert decide([a, b], [], measured=False)["recommendation"] is None
    assert (
        decide([candidate("a", [accepted] * 4), b], [], measured=True)["recommendation"]
        is None
    )
    assert decide([a, a | {"id": "c"}], [], measured=True)["reasons"] == [
        "wilson_intervals_overlap_or_touch"
    ]
    assert (
        decide([a, b | {"required_evidence_gaps": 1}], [], measured=True)[
            "recommendation"
        ]
        is None
    )
    assert decide([a], [], measured=True)["recommendation"] is None


def test_t06_cost_sources_and_incompatible_groups():
    data = demo()
    costs = view(data)["costs"]
    assert costs["paid_usage"]["receipts"][0]["amount"] == 0
    assert costs["subscription"]["receipts"][0]["allocated"] == 10
    assert costs["electricity"]["label"] == "estimate"
    assert costs["electricity"]["receipts"][0]["status"] == "stale_or_outside_window"
    assert costs["hardware"]["receipts"][0]["status"] == "unattributed"
    data["costs"] += [
        data["costs"][0],
        data["costs"][0] | {"id": "receipt-5", "unit": "EUR_minor"},
    ]
    assert view(data)["costs"]["paid_usage"]["status"] == "incompatible_groups"
    assert view(data)["costs"]["paid_usage"]["observed_receipt_count"] == 2
    data["costs"] = []
    assert all(r["status"] == "unavailable" for r in view(data)["costs"].values())
    assert view(demo())["costs"] == costs


def test_t07_read_only_operator_renderings(tmp_path):
    input_path = tmp_path / "projection.json"
    data = demo()
    empty = json.loads(invoke("--format", "json").stdout)
    data["manifest"]["coverage_end"] = "2026-12-03T14:25:00Z"
    for fixture in (data, demo()):
        input_path.write_text(json.dumps(fixture))
        before = input_path.read_bytes()
        json_output = invoke("--fixture", input_path, "--format", "json")
        human = invoke("--fixture", input_path)
        assert human.returncode == json_output.returncode == 0
        result = json.loads(json_output.stdout)
        assert result["snapshot"] in human.stdout
        assert result["MEASURED"] == empty["MEASURED"]
        for choice in result["MEASURED"]["decisions"].values():
            assert choice["status"] in human.stdout
        assert "rev-2" in human.stdout
        assert input_path.read_bytes() == before
        assert list(tmp_path.iterdir()) == [input_path]
        assert (
            invoke("--fixture", input_path, "--format", "json").stdout
            == json_output.stdout
        )
    input_path.write_text("{")
    assert invoke("--fixture", input_path).returncode == 2


def test_fixture_uses_its_own_capture_time():
    data = demo()
    data["manifest"]["captured_at"] = "2026-12-05T14:25:00Z"
    result = report(project(data))

    assert result["as_of"] == "2026-12-05T14:25:00Z"
    assert result["window_start"] == "2026-09-06T14:25:00Z"
    assert (
        "incomplete_fixture_coverage"
        in result["FIXTURE"]["decisions"]["setup"]["reasons"]
    )
    assert result["MEASURED"]["observed_at"] is None
    assert report()["as_of"] is None
    assert report()["window_start"] is None


def test_advisory_runs_with_only_python_and_the_report_package(tmp_path):
    shutil.copyfile(ROOT / "campo", tmp_path / "campo")
    package = tmp_path / "control_plane"
    package.mkdir()
    shutil.copyfile(ROOT / "control_plane" / "__init__.py", package / "__init__.py")
    shutil.copytree(
        ROOT / "control_plane" / "advisory",
        package / "advisory",
        ignore=shutil.ignore_patterns("__pycache__"),
    )

    result = invoke("--fixture", DEMO, "--format", "json", checkout=tmp_path)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["FIXTURE"]["manifest"]["class"] == "FIXTURE"


def test_unified_campo_and_advisory_help():
    root_help = subprocess.run(  # noqa: S603 -- fixed local Campo entrypoint
        [sys.executable, "-S", str(ROOT / "campo"), "--help"],
        cwd=ROOT,
        env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "{sandbox,host,advisory,discuss,deploy-access,delivery}" in root_help
    advisory_help = subprocess.run(  # noqa: S603 -- fixed local Campo entrypoint
        [sys.executable, "-S", str(ROOT / "campo"), "advisory", "--help"],
        cwd=ROOT,
        env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert (
        "{staffing,trace,identity,telemetry,scorecard,collect,priors,compare}"
        in advisory_help
    )
