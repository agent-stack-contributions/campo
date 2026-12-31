"""Verify the autonomous-research starter example validates cleanly."""

from pathlib import Path

import pytest
import yaml

from control_plane.sandbox import settings

REPO = Path(__file__).resolve().parents[1]
EXAMPLE_DIR = REPO / "examples" / "sandbox" / "autonomous-research"


def test_autonomous_research_example_files_exist_and_stay_generic() -> None:
    files = ("sandbox.yml", "charter.md", "decision-record.md", "README.md")
    for name in files:
        path = EXAMPLE_DIR / name
        assert path.is_file(), f"Missing {name}"
        text = path.read_text(encoding="utf-8")
        assert "CAM-" not in text, f"Internal ticket ID leaked into {name}"


def test_autonomous_research_sandbox_yaml_loads_through_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        settings,
        "host_settings",
        lambda: {
            "connections": {
                "codex": {"endpoint": "http://127.0.0.1:18000/v1"},
                "local": {"endpoint": "http://127.0.0.1:18818/v1"},
            }
        },
    )
    loaded = settings.load(
        EXAMPLE_DIR / "sandbox.yml",
        default_revision=lambda: "a" * 40,
        default_access=lambda: None,
    )
    assert loaded["network_zones"]["research"]["roles"] == ["researcher"]
    assert loaded["compute"]["queue"] is True
    assert loaded["experiments"]["mlflow"] is True
    peers = {p["id"] for p in loaded["organization"]["peers"]}
    assert peers == {"researcher", "analyst", "evaluator"}
    # Also verify raw YAML parses cleanly without duplicate keys or syntax issues.
    raw = yaml.safe_load((EXAMPLE_DIR / "sandbox.yml").read_text(encoding="utf-8"))
    assert raw["vm"]["cpus"] >= 2


def test_charter_rule_four_groups_repeated_attempts() -> None:
    charter = (EXAMPLE_DIR / "charter.md").read_text(encoding="utf-8")
    rule_four = charter.split("4. **Trace every experiment.**", 1)[1].split("5. ", 1)[0]
    flat = " ".join(rule_four.split())
    assert "same question or use the same data" in flat
    assert "what each changed in the decision" in flat
    assert "new independent evidence" in flat
    assert "customer outcome remains unresolved" in flat
    for outcome in (
        "continue",
        "consolidate",
        "switch approach",
        "involve another specialty",
        "stop",
    ):
        assert outcome in flat
    assert "campo-lead-playbook" not in rule_four
