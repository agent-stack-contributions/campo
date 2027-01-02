"""The evidence check reports a reading method without changing any verdict."""

import json
from itertools import product

import pytest

from control_plane.delivery import evidence, evidence_method
from control_plane.delivery.evidence_forgejo import NO, UNKNOWN, YES
from tests.test_delivery_evidence import (
    LOGIN,
    PERMISSION,
    REPO,
    REVIEWER,
    FakePaperclip,
    forge,
)

FILE = f"forgejo:{REPO}@abc123:docs/a.md"
COMMIT = f"forgejo:{REPO}@abc123"
PULL = f"forgejo:{REPO}#7"
TASK = "paperclip:CAM-10"
PACKET = "paperclip:CAM-10/documents/packet"
HELD = "paperclip:CAM-20/comments/c1"
GONE = "paperclip:CAM-404"
LINKED = "paperclip:CAM-1/documents/plan"
CI_RUN = "artifact:ci/run/1"
WORKSPACE = "workspace:/x"
REFS = (FILE, COMMIT, PULL, TASK, PACKET, HELD, GONE, LINKED, CI_RUN, WORKSPACE)
# Every declaration a lead can make, including none at all.
DECLARATIONS = (
    (),
    ("none",),
    ("terminal",),
    ("repository",),
    ("paperclip-documents",),
    ("repository", "paperclip-documents"),
    ("terminal", "repository", "paperclip-documents"),
)


def report(
    *names: str,
    refs: tuple[str, ...] = REFS,
    mode: str = evidence.VERIFY,
    permission: str = "read",
) -> evidence.Report:
    checker = evidence.Checker(
        paperclip=FakePaperclip(),
        forgejo=forge(
            {
                PERMISSION: (200, {"permission": permission}),
                f"collaborators/{LOGIN}": (204, None),
            }
        ),
        reviewer=REVIEWER,
        task="CAM-10",
    )
    items = [evidence.Evidence(ref) for ref in refs]
    return evidence.check(checker, mode, items, evidence_method.tools_from(names))


def methods(*names: str) -> dict[str, str]:
    return {row.ref: row.method for row in report(*names).rows}


def test_tools_never_change_a_verdict_dispatch_or_preliminary():
    """A reading tool must never turn no or unknown into yes, or yes into unknown."""
    for mode, permission in product(
        (evidence.VERIFY, evidence.DESIGN), ("read", "none")
    ):
        plain = report(mode=mode, permission=permission)
        assert {row.readable for row in plain.rows} >= {YES, NO, UNKNOWN}
        for names in DECLARATIONS:
            found = report(*names, mode=mode, permission=permission)
            assert [(r.readable, r.offline, r.reason) for r in found.rows] == [
                (r.readable, r.offline, r.reason) for r in plain.rows
            ]
            assert (found.dispatch, found.preliminary) == (
                plain.dispatch,
                plain.preliminary,
            )
            for ref in REFS:
                one = report(*names, refs=(ref,), mode=mode, permission=permission)
                bare = report(refs=(ref,), mode=mode, permission=permission)
                assert one.dispatch == bare.dispatch
                assert one.preliminary == bare.preliminary


def test_without_declared_tools_the_method_is_not_confirmed_and_yes_stays_final():
    found = report(refs=(FILE, TASK))
    assert [row.readable for row in found.rows] == [YES, YES]
    assert {row.method for row in found.rows} == {"not confirmed"}
    assert found.dispatch
    assert not found.preliminary
    text = evidence.markdown(found)
    assert "--reviewer-tool" in text
    assert "preliminary" not in text


def test_each_tool_opens_only_what_it_can_read():
    terminal = methods("terminal")
    assert {terminal[r] for r in (FILE, COMMIT, PULL, TASK, PACKET, LINKED)} == {
        "terminal"
    }
    repository = methods("repository")
    assert repository[FILE] == "repository"
    assert repository[COMMIT] == repository[PULL] == "repository (files only)"
    assert repository[TASK] == repository[PACKET] == "none"
    documents = methods("paperclip-documents")
    assert documents[PACKET] == documents[LINKED] == "paperclip-documents"
    assert documents[TASK] == documents[FILE] == "none"
    assert methods("repository", "terminal")[FILE] == "terminal, repository"


def test_no_method_is_shown_when_access_already_rules_the_row_out():
    found = methods("terminal")
    assert found[HELD] == found[GONE] == found[WORKSPACE] == ""
    assert found[CI_RUN] == "not confirmed"


def test_a_reviewer_without_a_reading_tool_is_called_out_but_not_held():
    found = report("none", refs=(FILE,))
    assert (found.rows[0].readable, found.rows[0].method) == (YES, "none")
    assert found.dispatch
    text = evidence.markdown(found)
    assert "| yes | yes | - | none | - |" in text
    assert "none of the reviewer's tools opens" in text
    assert "--reviewer-tool" not in text


def test_the_repository_tools_come_with_a_reminder_about_their_own_list():
    note = "open only the repositories in their own configuration"
    assert note in evidence.markdown(report("repository", refs=(PULL,)))
    assert note not in evidence.markdown(report("terminal", refs=(PULL,)))


def test_an_external_yes_was_opened_by_the_reviewer_whatever_the_tools():
    method = evidence_method.reading_method
    for names in DECLARATIONS:
        tools = evidence_method.tools_from(names)
        assert method("external", YES, tools) == "reviewer-reported"
        assert method("external", UNKNOWN, tools) == "not confirmed"
        assert method("external", NO, tools) == ""


def test_malformed_references_have_no_confirmed_method():
    refs = ("forgejo:bad", "paperclip:not a ref!", "external:x")
    found = report("terminal", refs=refs)
    assert {row.method for row in found.rows} == {"not confirmed"}


def test_bad_declarations_are_refused():
    with pytest.raises(ValueError, match="combined"):
        evidence_method.tools_from(["none", "terminal"])
    with pytest.raises(ValueError, match="unknown reviewer tools"):
        evidence_method.tools_from(["browser"])


def test_main_reads_reviewer_tools_and_refuses_a_contradiction(monkeypatch, capsys):
    monkeypatch.setattr(evidence, "paperclip_from_env", FakePaperclip)
    argv = ["--reviewer", REVIEWER, "--task", "CAM-10", "--mode", "verify"]
    argv += ["--ref", PACKET, "--format", "json"]
    for names, expected in (
        ([], "not confirmed"),
        (["none"], "none"),
        (["terminal", "paperclip-documents"], "terminal, paperclip-documents"),
    ):
        flags = [part for name in names for part in ("--reviewer-tool", name)]
        assert evidence.main([*argv, *flags]) == 0
        row = json.loads(capsys.readouterr().out)["rows"][0]
        assert (row["readable"], row["method"]) == (YES, expected)
    clash = ["--reviewer-tool", "none", "--reviewer-tool", "terminal"]
    assert evidence.main([*argv, *clash]) == 2
    assert "can't be combined" in capsys.readouterr().err
    with pytest.raises(SystemExit) as stop:
        evidence.main([*argv, "--reviewer-tool", "browser"])
    assert stop.value.code == 2
