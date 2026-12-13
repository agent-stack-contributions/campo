"""The reuse-first rules Campo ships to every agent and project (CAM-363)."""

from pathlib import Path

from control_plane.sandbox import staffing

ROOT = Path(__file__).resolve().parents[1]


def flat(text: str) -> str:
    return " ".join(text.split())


def test_the_default_reuse_rule_stays_short_and_names_the_package_checks():
    # The brief rides on every agent turn, so it must stay brief.
    assert len(staffing.REUSE_BRIEF) < 600
    brief = flat(staffing.REUSE_BRIEF)
    assert "Use existing tools before writing custom code." in brief
    assert "In each pull request, name the platform feature or library" in brief
    assert "`pip index versions NAME`" in brief
    assert "`npm view NAME version license`" in brief
    assert staffing.DEFAULT_RULES.startswith(staffing.REUSE_BRIEF)
    assert staffing.MANAGER_BRIEF.endswith(staffing.DEFAULT_RULES)


def test_the_starter_and_campo_ask_the_same_pull_request_question():
    starter = flat((ROOT / "examples/repository/AGENTS.md").read_text())
    template = flat((ROOT / ".github/pull_request_template.md").read_text())
    assert "## Use existing tools before writing custom code" in starter
    assert "which existing platform feature or open-source library did you check" in (
        starter
    )
    assert "What existing platform feature or open-source library did you check" in (
        template
    )


def test_example_sandbox_configs_carry_reuse_first_review_rules():
    for name in (
        "campo-development.yml",
        "greenfield-project.yml",
        "maintainer-team.yml",
        "mixed-models.yml",
    ):
        text = flat((ROOT / "examples/sandbox" / name).read_text())
        assert "reimplements behavior that the platform" in text, name
