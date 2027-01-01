"""Shared sandbox rules for authors and reviewers."""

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


def test_review_rules_reach_authors_and_reviewers_without_naming_a_provider():
    assert len(staffing.REVIEW_BRIEF) < 500
    assert staffing.REVIEW_BRIEF in staffing.DEFAULT_RULES
    brief = flat(staffing.REVIEW_BRIEF)
    assert "Authors and reviewers" in brief
    assert "external service or container image" in brief
    assert "real service or image, or say why it couldn't run" in brief
    assert "limit, timeout, retry or provider-specific branch" in brief
    assert "missing values, nulls and values that aren't objects" in brief
    assert "Test malformed and empty responses" in brief
    for name in ("Forgejo", "Paperclip", "Hermes"):
        assert name not in brief


def test_the_lead_copies_every_default_rule_to_new_teammates():
    lead = flat((ROOT / "control_plane/sandbox/team-lead.md").read_text())
    assert (
        "Copy the reuse, review and writing rules at the end of these instructions "
        "into each new teammate's instructions."
    ) in lead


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
