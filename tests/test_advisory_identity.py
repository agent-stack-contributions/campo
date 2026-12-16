import json
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from control_plane.advisory import identity

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "tests/fixtures/advisory/trace"
FIXTURE = EXAMPLES / "identity-fixture.json"


def load() -> list[dict[str, Any]]:
    return cast(list[dict[str, Any]], json.loads(FIXTURE.read_text(encoding="utf-8")))


def test_fixture_aggregate_values() -> None:
    result = identity.aggregate(load())
    alpha, beta = result["identities"]["alpha"], result["identities"]["beta"]
    assert result["unattributed"] == ["SYN-6", "SYN-7"]
    assert alpha["roles"] == ["engineer", "engineer+reviewer"]
    assert alpha["review_rounds_to_approval"] == {
        "tasks_measured": 3,
        "mean": 2.0,
        "max": 3,
    }
    assert alpha["rework_rate"]["rate"] == 0.6667
    assert alpha["elapsed_seconds"]["median"] == 3600
    assert alpha["defect_escapes"] == {"tasks_measured": 3, "total": 1}
    assert (
        alpha["token_efficiency_by_task_type"]["feature"]["tokens_per_approved_task"]
        == 2750.0
    )
    # SYN-5: never approved, elapsed unknown, one token count missing.
    assert beta["approved_tasks"] == 1
    assert beta["elapsed_seconds"]["tasks_measured"] == 1
    assert beta["token_efficiency_by_task_type"]["bugfix"]["tokens"] == "unknown"
    # SYN-4 reports no defects list: unknown, not zero.
    assert beta["defect_escapes"] == {"tasks_measured": 1, "total": 2}


def test_output_is_deterministic_and_order_independent() -> None:
    bundles = load()
    assert identity.aggregate(bundles) == identity.aggregate(bundles[::-1])


def test_committed_sample_matches_output() -> None:
    result = identity.aggregate(load())
    sample = (EXAMPLES / "identity-sample.json").read_text(encoding="utf-8")
    assert json.loads(sample) == result
    markdown = (EXAMPLES / "identity-sample.md").read_text(encoding="utf-8")
    assert markdown == identity.render_markdown(result) + "\n"


def test_no_identity_or_mixed_identity_is_unattributed() -> None:
    base = {"issue": {"identifier": "X-1"}, "runs": [{"agentId": "a"}]}
    assert identity.task_record(base)["identity"] is None
    mixed = {
        **base,
        "runs": [{"agentId": "a"}, {"agentId": "b"}],
        "agents": {"a": {"campoIdentity": "one"}, "b": {"campoIdentity": "two"}},
    }
    assert identity.task_record(mixed)["identity"] is None


def test_rounds_to_approval() -> None:
    state = lambda *s: [{"state": x} for x in s]  # noqa: E731
    assert identity.rounds_to_approval(None) == ("unknown", "unknown")
    assert identity.rounds_to_approval(state("COMMENT")) == ("unknown", "unknown")
    assert identity.rounds_to_approval(state("REQUEST_CHANGES")) == ("unknown", True)
    assert identity.rounds_to_approval(state("APPROVED", "REQUEST_CHANGES")) == (
        1,
        True,
    )


def test_tokens_unknown_unless_fully_measured() -> None:
    assert identity.run_tokens(None) == "unknown"
    assert identity.run_tokens([{"usageJson": {"inputTokens": True}}]) == "unknown"
    assert (
        identity.run_tokens([{"usageJson": {"inputTokens": 1, "outputTokens": 2}}]) == 3
    )


@pytest.mark.parametrize(
    "bad",
    [
        {},
        [1],
        [{"issue": {}, "agents": []}],
        [{"issue": {}, "task_type": 3}],
        [{"issue": {}, "runs": [{"agentId": "a"}], "agents": {"a": 1}}],
    ],
)
def test_wrong_shapes_rejected(bad: object) -> None:
    with pytest.raises(ValueError, match=r"must|needs"):
        identity.aggregate(bad)


def run_cli(*args: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- fixed local interpreter and script
        [
            sys.executable,
            "-S",
            str(ROOT / "campo"),
            "advisory",
            "identity",
            *map(str, args),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_outputs_and_errors(tmp_path: Path) -> None:
    done = run_cli(FIXTURE)
    assert done.returncode == 0
    assert done.stdout == (EXAMPLES / "identity-sample.md").read_text(encoding="utf-8")
    assert json.loads(run_cli(FIXTURE, "--format", "json").stdout)["unattributed"]
    bad = tmp_path / "bad.json"
    bad.write_text("{}", encoding="utf-8")
    assert run_cli(bad).stderr == "Campo advisory aggregate: invalid_bundle\n"
    assert run_cli(tmp_path / "none.json").returncode == 1
    assert run_cli("--nope").returncode == 2
