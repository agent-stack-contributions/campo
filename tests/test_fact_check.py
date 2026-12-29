"""Tests for the check that a rewritten document kept its facts."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from control_plane.host import fact_check, practices

CHANGED = [
    ("Keep the error rate below 1%.", "Keep the error rate at 1% or less."),
    ("Alert when load is < 5.", "Alert when load is <= 5."),
    ("The budget is €50,000.", "The budget is €5,000."),
    ("The budget is €50,000.", "The budget is $50,000."),
    ("Launch on 31 January 2027.", "Launch on 31 March 2027."),
    ("Launch on 31 January 2027 in two regions.", "Launch in two regions."),
    ("Publish only if both reviewers approve.", "Publish if both reviewers approve."),
    ("Refunds take 14 days, except for custom orders.", "Refunds take 14 days."),
    ("Store at most 100 records per user.", "Store about 100 records per user."),
    ("The vendor must encrypt backups.", "The vendor should encrypt backups."),
    ("The vendor must not share data.", "The vendor must share data."),
    ("Replies take under 200 ms.", "Replies take under 200 seconds."),
    ("Stop unless uptime is at least 99.9%.", "Stop if uptime is at least 99.9%."),
    ("Pay by 2027-02-01.", "Pay after 2027-02-01."),
    ("The minimum order is 5.", "The maximum order is 5."),
    ("The plan has twenty seats.", "The plan has thirty seats."),
    ("The plan has twenty-five seats.", "The plan has twenty-six seats."),
    ("The market is worth $5 trillion.", "The market is worth $5."),
    ("The fee is .5%.", "The fee is .7%."),
    ("Tokens last 5h.", "Tokens last 5d."),
    ("Doors open at 5pm.", "Doors open at 5am."),
    ("Install v2.1 first.", "Install v3.1 first."),
    ("Backups run daily.", "Backups run monthly."),
    ("Aim for sub-200 ms replies.", "Aim for sub-200 second replies."),
    ("Certify to ISO-27001.", "Certify to ISO-27002."),
    ("Buy min 5 seats.", "Buy 5 seats."),
    ("Launch is Jan. 15, 2027.", "Launch is Feb. 15, 2027."),
    ("Deadline is Sept. 3rd.", "Deadline is Oct. 3rd."),
    ("Target is Mar. 2027.", "Target is Apr. 2027."),
    ("Keep errors <1%.", "Keep errors <=1%."),
    ("Keep errors <1%.", "Keep errors >1%."),
    ("Use <=5 GB.", "Use >=5 GB."),
    ("Wait ~5 days.", "Wait 5 days."),
    ("Score must be ≤10.", "Score must be <10."),
    ("Budget is 1.255 hundred.", "Budget is 1.25 hundred."),
    ("Limit is 1.2345 thousand.", "Limit is 1.234 thousand."),
    ("Net is -$5.", "Net is $5."),
    ("Net is \u2212€10.", "Net is €10."),
]
HARMLESS = [
    ("The error rate must stay below 1%.", "Error rates must stay under 1 percent."),
    (
        "We need 1,000 units by 31 January 2027.",
        "By January 31, 2027, we need 1000 units.",
    ),
    (
        "It costs $1.5 million and takes three weeks.",
        "It takes 3 weeks and costs $1,500,000.",
    ),
    ("Use no more than 5 GB.", "Use at most 5 GB."),
    ("Order a minimum of twenty-five.", "Order at least 25."),
    ("Tokens last 5h and cost .5%.", "Tokens last 5 hours and cost 0.5%."),
    ("Backups run daily at 5pm.", "Backups run every day at 5 pm."),
    ("List the top-5 risks.", "List the top 5 risks."),
    ("Wait 5 min 30 sec.", "Wait 5 minutes 30 seconds."),
    ("This is a really good way to help the team.", "This helps the team."),
    ("1. Buy 3 desks.\n2. Paint.", "1. Paint.\n2. Buy 3 desks."),
    ("Keep errors <1%.", "Keep errors below 1%."),
    ("Use <=5 GB.", "Use at most 5 GB."),
    ("Wait ~5 days.", "Wait about 5 days."),
    ("Allow 0.5k requests.", "Allow 500 requests."),
    ("Net is -$5.", "Net is $-5."),
]


@pytest.mark.parametrize(("old", "new"), CHANGED)
def test_reports_a_changed_fact(old: str, new: str) -> None:
    findings = fact_check.compare(f"Intro.\n\n{old}", f"Intro.\n\n{new}")
    assert findings
    note = fact_check.report(findings)
    assert old in note
    assert new in note


@pytest.mark.parametrize(("old", "new"), HARMLESS)
def test_stays_quiet_when_only_the_wording_changed(old: str, new: str) -> None:
    assert fact_check.compare(old, new) == []


def test_reports_a_whole_dropped_sentence() -> None:
    findings = fact_check.compare("We sell tea. Orders ship in 2 days.", "We sell tea.")
    assert [(f["missing"], f["after"]) for f in findings] == [(["2 day"], "")]


def test_a_clean_result_says_what_the_check_cannot_see() -> None:
    findings = fact_check.compare("Ana approves it.", "Ben approves it.")
    assert findings == []
    note = fact_check.report(findings)
    for missed in ("number formats", "swap places", "changed names or meaning"):
        assert missed in note


def _revisions(*bodies: str) -> str:
    # Paperclip returns the newest revision first.
    rows = [{"revisionNumber": n, "body": b} for n, b in enumerate(bodies, start=1)]
    return json.dumps(rows[::-1])


def test_the_shipped_skill_script_compares_paperclip_revisions(tmp_path: Path) -> None:
    skill = practices.write_host_skills(tmp_path / "skills") / "campo-fact-check"
    assert "${HERMES_SKILL_DIR}/fact_check.py" in (skill / "SKILL.md").read_text()

    def run(*extra: str) -> subprocess.CompletedProcess[str]:
        # -I proves the script needs nothing from the Campo checkout.
        script = str(skill / "fact_check.py")
        return subprocess.run(  # noqa: S603 - fixed interpreter and generated script
            [sys.executable, "-I", script, "--revisions", "-", *extra],
            input=_revisions("Pay 5 euros.", "Pay 6 euros.", "Please pay 6 euros."),
            capture_output=True,
            text=True,
            check=False,
        )

    latest = run()
    assert (latest.returncode, "No changed" in latest.stdout) == (0, True)
    whole_rewrite = run("--old", "1")
    assert whole_rewrite.returncode == 0
    assert "Missing: 5 €" in whole_rewrite.stdout


@pytest.mark.parametrize(
    "content",
    [
        "",
        "{}",
        "[]",
        '{"error": "not found"}',
        _revisions("Only one."),
        _revisions("**", "```"),
        _revisions("Pay 5 euros.", "Pay 5 euros."),
        _revisions("Pay 5 euros.", "Pay 6 euros \ud800."),
        "[" * 200_000,
        json.dumps(
            [
                {"revisionNumber": True, "body": "Pay 5."},
                {"revisionNumber": 2, "body": "Pay 6."},
            ]
        ),
        json.dumps(["not-a-dict"]),
        json.dumps(
            [
                {"revisionNumber": 1, "body": "Pay 5."},
                {"revisionNumber": 1, "body": "Pay 6."},
            ]
        ),
    ],
)
def test_unusable_input_never_looks_like_a_clean_result(
    content: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "revisions.json"
    source.write_text(content, encoding="utf-8")
    unusable = 2
    assert fact_check.main(["--revisions", str(source)]) == unusable
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "didn't run" in captured.err


@pytest.mark.parametrize("old", ["2", "3"])
def test_old_revision_must_come_before_the_new_one(
    old: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "revisions.json"
    source.write_text(_revisions("Pay 5.", "Pay 6.", "Pay 7."), encoding="utf-8")
    unusable = 2
    args = ["--revisions", str(source), "--old", old, "--new", "2"]
    assert fact_check.main(args) == unusable
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "must come before" in captured.err


def test_old_and_new_flags_are_rejected_for_plain_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = tmp_path / "old.md"
    second = tmp_path / "new.md"
    first.write_text("Pay 5 euros.", encoding="utf-8")
    second.write_text("Pay 6 euros.", encoding="utf-8")
    unusable = 2
    assert fact_check.main([str(first), str(second), "--old", "1"]) == unusable
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "only apply with --revisions" in captured.err
