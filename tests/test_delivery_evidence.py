"""Tests for the evidence check that runs before a review is sent."""

import json
from typing import Any

import pytest

from control_plane.clients.http import ClientError, Response
from control_plane.delivery import evidence
from control_plane.delivery.evidence_forgejo import NO, UNKNOWN, YES

COMPANY = "company-1"
REVIEWER = "11111111-2222-3333-4444-555555555555"
LOGIN = "pc-11111111222233334444555555555555"
OWNER = "99999999-8888-7777-6666-555555555555"
TASK = {
    "id": "task-id",
    "identifier": "CAM-10",
    "companyId": COMPANY,
    "assigneeAgentId": REVIEWER,
    "ancestors": [{"id": "parent-id", "identifier": "CAM-1"}],
}
REPO = "campo-team/campo"


def agent(
    membership: str | None = "active",
    *,
    managed: bool = True,
    permissions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The reviewer's agent record as a lead sees it.

    By default it is a managed Hermes profile (a `task_bridge` key) with the
    standard trust preset and an active membership.
    """
    record: dict[str, Any] = {
        "id": REVIEWER,
        "companyId": COMPANY,
        "adapterType": "hermes_gateway",
        "adapterConfig": {"managedProfile": managed},
        "permissions": {"canCreateAgents": False}
        if permissions is None
        else permissions,
    }
    if membership is not None:
        record["access"] = {"membership": {"status": membership}}
    return record


class FakePaperclip:
    """Answers GETs from a path table and raises a 404 for anything else."""

    def __init__(self, extra: dict[str, Any] | None = None) -> None:
        self.paths: dict[str, Any] = {
            f"/api/agents/{REVIEWER}": agent(),
            "/api/issues/CAM-10": TASK,
            "/api/issues/CAM-1": {
                "id": "parent-id",
                "identifier": "CAM-1",
                "companyId": COMPANY,
            },
            "/api/issues/CAM-20": {
                "id": "other-id",
                "identifier": "CAM-20",
                "companyId": COMPANY,
                "assigneeAgentId": OWNER,
            },
            "/api/issues/CAM-30": {
                "id": "mine-id",
                "identifier": "CAM-30",
                "companyId": COMPANY,
                "projectId": "project-1",
                "assigneeAgentId": OWNER,
                "createdByAgentId": REVIEWER,
                "ancestors": [],
            },
            "/api/issues/other-id/comments/c1": {"id": "c1", "authorAgentId": OWNER},
            "/api/issues/other-id/documents/out": {
                "key": "out",
                "createdByAgentId": OWNER,
            },
            "/api/issues/parent-id/comments/c2": {"id": "c2", "authorAgentId": OWNER},
            "/api/issues/parent-id/documents/plan": {
                "key": "plan",
                "createdByAgentId": OWNER,
            },
            "/api/issues/task-id/documents/packet": {"key": "packet"},
            **(extra or {}),
        }
        self.calls: list[tuple[str, Any]] = []

    def __call__(self, path: str, body: Any = None, method: str | None = None) -> Any:
        self.calls.append((method or ("GET" if body is None else "POST"), path))
        if path not in self.paths:
            raise ClientError("GET", path, 404)
        value = self.paths[path]
        if isinstance(value, int):
            raise ClientError("GET", path, value)
        return value


class FakeForgejo:
    """Answers GETs from a path table as (status, body); anything else is 404."""

    def __init__(self, paths: dict[str, tuple[int, Any]]) -> None:
        self.paths = paths
        self.calls: list[tuple[str, str]] = []

    def request(self, method: str, path: str, body: Any = None) -> Response:
        self.calls.append((method, path))
        status, data = self.paths.get(path, (404, None))
        return Response(status, data)


def forge(access: dict[str, tuple[int, Any]] | None = None) -> FakeForgejo:
    """A private repository with one pull request, one commit and one file."""
    paths: dict[str, tuple[int, Any]] = {
        f"/repos/{REPO}": (200, {"private": True}),
        f"/repos/{REPO}/pulls/7": (200, {"user": {"login": "pc-owner"}}),
        f"/repos/{REPO}/git/commits/abc123": (200, {"author": {"login": "pc-owner"}}),
        f"/repos/{REPO}/contents/docs/a.md?ref=abc123": (200, {"name": "a.md"}),
    }
    for name, answer in (access or {}).items():
        paths[name if name.startswith("/teams/") else f"/repos/{REPO}/{name}"] = answer
    return FakeForgejo(paths)


def checker(
    paperclip: FakePaperclip | None = None, forgejo: FakeForgejo | None = None
) -> evidence.Checker:
    return evidence.Checker(
        paperclip=paperclip or FakePaperclip(),
        forgejo=forgejo,
        reviewer=REVIEWER,
        task="CAM-10",
    )


def one(ref: str, *, forgejo: FakeForgejo | None = None, **kw: Any) -> evidence.Row:
    return checker(forgejo=forgejo).row(evidence.Evidence(ref, **kw))


def test_forgejo_login_matches_the_managed_agent_account():
    assert evidence.forgejo_login(REVIEWER) == LOGIN


def test_another_company_is_unreadable_and_a_missing_item_is_missing():
    paperclip = FakePaperclip(
        {"/api/issues/X-1": {"id": "x", "identifier": "X-1", "companyId": "other"}}
    )
    row = checker(paperclip).row(evidence.Evidence("paperclip:X-1"))
    assert row.readable == NO
    assert "another company" in row.reason
    assert "CAM-10" in row.reason
    assert one("paperclip:CAM-404").readable == evidence.MISSING
    assert one("paperclip:CAM-20/comments/gone").readable == evidence.MISSING


def test_a_paperclip_error_is_unknown_never_readable():
    paperclip = FakePaperclip({"/api/issues/CAM-50": 500})
    row = checker(paperclip).row(evidence.Evidence("paperclip:CAM-50"))
    assert row.readable == UNKNOWN


def test_a_workspace_path_is_never_readable():
    row = one("workspace:/opt/data/other-agent/out.json")
    assert row.readable == NO
    assert one("workspace:/opt/data/owner/candidate.json").readable == NO
    assert "packet" in row.reason


def test_an_unknown_kind_of_reference_is_unknown():
    assert one("artifact:https://ci.example/run/1").readable == UNKNOWN
    assert one("paperclip:not a ref!").readable == UNKNOWN


def test_a_live_host_need_moves_the_row_to_host_qualification():
    row = one("paperclip:CAM-10", needs=("vm",))
    assert row.readable == YES
    assert not row.offline
    assert "host qualification" in row.reason


PERMISSION = f"collaborators/{LOGIN}/permission"
FORBIDDEN = (403, {"message": "Only admins can query all permissions"})


def test_forgejo_read_permission_makes_every_object_kind_readable():
    forgejo = forge(
        {
            PERMISSION: (200, {"permission": "read"}),
            f"collaborators/{LOGIN}": (204, None),
        }
    )
    for ref in (f"forgejo:{REPO}#7", f"forgejo:{REPO}@abc123"):
        row = one(ref, forgejo=forgejo)
        assert (row.readable, row.owner) == (YES, "pc-owner")
    row = one(f"forgejo:{REPO}@abc123:docs/a.md", forgejo=forgejo)
    assert row.readable == YES


def test_forgejo_no_access_and_a_missing_object():
    forgejo = forge({PERMISSION: (200, {"permission": "none"})})
    assert one(f"forgejo:{REPO}#7", forgejo=forgejo).readable == NO
    assert one(f"forgejo:{REPO}#8", forgejo=forgejo).readable == evidence.MISSING


def test_a_public_repository_is_readable_without_a_permission_lookup():
    forgejo = forge()
    forgejo.paths[f"/repos/{REPO}"] = (200, {"private": False})
    assert one(f"forgejo:{REPO}#7", forgejo=forgejo).readable == YES
    assert ("GET", f"/repos/{REPO}/{PERMISSION}") not in forgejo.calls


def test_team_membership_is_used_when_the_permission_lookup_is_forbidden():
    teams = [
        {
            "id": 2,
            "permission": "write",
            "units_map": {"repo.code": "write", "repo.pulls": "write"},
        },
        {
            "id": 4,
            "permission": "read",
            "units_map": {"repo.code": "read", "repo.pulls": "read"},
        },
    ]
    forgejo = forge(
        {
            PERMISSION: FORBIDDEN,
            "teams": (200, teams),
            f"/teams/2/members/{LOGIN}": (404, None),
            f"/teams/4/members/{LOGIN}": (200, {"login": LOGIN}),
        }
    )
    assert one(f"forgejo:{REPO}#7", forgejo=forgejo).readable == YES


def test_a_lead_without_admin_view_gets_unknown_not_yes():
    """What a normal lead token sees on the reference Forgejo: 403 everywhere."""
    teams = [
        {
            "id": 4,
            "permission": "read",
            "units_map": {"repo.code": "read", "repo.pulls": "read"},
        }
    ]
    forgejo = forge(
        {
            PERMISSION: FORBIDDEN,
            "teams": (200, teams),
            f"/teams/4/members/{LOGIN}": FORBIDDEN,
        }
    )
    row = one(f"forgejo:{REPO}#7", forgejo=forgejo)
    assert row.readable == UNKNOWN
    assert "can't see" in row.reason


def test_forbidden_permission_with_404_team_check_is_unknown():
    """Real Forgejo returns 404 (not 403) on team membership to plain collaborators."""
    teams = [
        {
            "id": 4,
            "permission": "read",
            "units_map": {"repo.code": "read", "repo.pulls": "read"},
        }
    ]
    forgejo = forge(
        {
            PERMISSION: FORBIDDEN,
            "teams": (200, teams),
            f"/teams/4/members/{LOGIN}": (404, None),
            f"collaborators/{LOGIN}": (404, None),
        }
    )
    assert one(f"forgejo:{REPO}#7", forgejo=forgejo).readable == UNKNOWN


def test_an_internal_repository_is_not_treated_as_public():
    forgejo = forge({PERMISSION: (200, {"permission": "none"})})
    forgejo.paths[f"/repos/{REPO}"] = (200, {"private": False, "internal": True})
    row = one(f"forgejo:{REPO}#7", forgejo=forgejo)
    assert row.readable == NO


def test_without_a_forgejo_token_forgejo_rows_are_unknown():
    assert one(f"forgejo:{REPO}#7").readable == UNKNOWN


def test_access_is_looked_up_once_per_repository_and_unit():
    forgejo = forge({PERMISSION: (200, {"permission": "read"})})
    check = checker(forgejo=forgejo)
    check.row(evidence.Evidence(f"forgejo:{REPO}#7"))
    check.row(evidence.Evidence(f"forgejo:{REPO}#8"))
    check.row(evidence.Evidence(f"forgejo:{REPO}@abc123"))
    check.row(evidence.Evidence(f"forgejo:{REPO}@abc123:README.md"))
    lookups = [call for call in forgejo.calls if call[1].endswith("/permission")]
    assert len(lookups) == 2


BASELINE = "paperclip:CAM-10/documents/packet"
# The candidate output sits only in a comment on the source owner's task (#318).
CANDIDATE = "paperclip:CAM-20/comments/c1"


def test_issue_318_design_goes_out_now_and_shows_the_evidence_owner():
    """The reviewer sees the baseline, not the candidate output: plan now."""
    items = [evidence.Evidence(BASELINE), evidence.Evidence(CANDIDATE, OWNER)]
    report = evidence.check(checker(), evidence.DESIGN, items)
    assert report.dispatch
    assert report.preliminary
    assert [row.owner for row in report.holding] == [OWNER]
    assert "Send the design request now" in evidence.markdown(report)


def test_issue_318_verify_holds_until_the_owner_attaches_a_packet():
    paperclip = FakePaperclip()
    items = [evidence.Evidence(BASELINE), evidence.Evidence(CANDIDATE, OWNER)]
    held = evidence.check(checker(paperclip), evidence.VERIFY, items)
    assert not held.dispatch
    text = evidence.markdown(held)
    assert "Don't send the verification request yet" in text
    assert "same task" in text
    assert OWNER in text
    # The owner attaches the comparison and revision as a packet on the review task.
    paperclip.paths["/api/issues/task-id/documents/candidate"] = {
        "key": "candidate",
        "createdByAgentId": OWNER,
    }
    items[1] = evidence.Evidence("paperclip:CAM-10/documents/candidate")
    ready = evidence.check(checker(paperclip), evidence.VERIFY, items)
    assert ready.dispatch
    assert not ready.preliminary
    assert ready.task == "CAM-10"


def test_unknown_rows_warn_and_keep_the_verdict_preliminary_but_do_not_hold():
    items = [evidence.Evidence(BASELINE), evidence.Evidence("artifact:ci/run/1")]
    report = evidence.check(checker(), evidence.VERIFY, items)
    assert report.dispatch
    assert report.preliminary
    text = evidence.markdown(report)
    assert "Send the verification request now" in text
    assert "Warning" in text


def test_a_host_only_row_holds_verification_but_not_design():
    items = [evidence.Evidence(BASELINE, needs=("docker",))]
    assert not evidence.check(checker(), evidence.VERIFY, items).dispatch
    assert evidence.check(checker(), evidence.DESIGN, items).dispatch


def test_the_check_only_reads():
    paperclip = FakePaperclip()
    forgejo = forge({PERMISSION: (200, {"permission": "read"})})
    items = [
        evidence.Evidence(CANDIDATE, OWNER),
        evidence.Evidence(f"forgejo:{REPO}#7"),
    ]
    evidence.check(checker(paperclip, forgejo), evidence.VERIFY, items)
    assert {method for method, _ in paperclip.calls} == {"GET"}
    assert {method for method, _ in forgejo.calls} == {"GET"}


def test_an_unknown_mode_is_refused():
    with pytest.raises(ValueError, match="mode"):
        evidence.check(checker(), "approve", [])


def test_evidence_file_reads_strings_objects_and_needs():
    items = evidence.evidence_from(
        {"evidence": ["paperclip:CAM-1", {"ref": "workspace:/x", "owner": "Ana"}]}
    )
    assert items == [
        evidence.Evidence("paperclip:CAM-1"),
        evidence.Evidence("workspace:/x", "Ana"),
    ]
    assert evidence.evidence_from([{"ref": "r", "needs": ["VM"]}])[0].needs == ("vm",)
    with pytest.raises(ValueError, match="needs"):
        evidence.evidence_from([{"ref": "r", "needs": ["gpu"]}])
    with pytest.raises(ValueError, match="ref"):
        evidence.evidence_from([{"owner": "Ana"}])


def test_main_exits_one_while_verification_is_held(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(evidence, "paperclip_from_env", FakePaperclip)
    monkeypatch.delenv("CAMPO_FORGEJO_TOKEN", raising=False)
    listing = tmp_path / "evidence.json"
    listing.write_text(json.dumps([BASELINE, {"ref": CANDIDATE, "owner": OWNER}]))
    argv = ["--reviewer", REVIEWER, "--task", "CAM-10", "--evidence", str(listing)]
    assert evidence.main([*argv, "--mode", "verify"]) == 1
    assert f"| `{CANDIDATE}` | no | yes | {OWNER} |" in capsys.readouterr().out
    assert evidence.main([*argv, "--mode", "design", "--format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dispatch"] is True
    assert report["preliminary"] is True


def test_main_reports_a_bad_evidence_file(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(evidence, "paperclip_from_env", FakePaperclip)
    listing = tmp_path / "evidence.json"
    listing.write_text("{}")
    argv = ["--reviewer", REVIEWER, "--task", "CAM-10", "--mode", "verify"]
    assert evidence.main([*argv, "--evidence", str(listing)]) == 2
    listing.write_text(json.dumps([{"ref": "r", "needs": ["gpu"]}]))
    assert evidence.main([*argv, "--evidence", str(listing)]) == 2
    assert "evidence check failed" in capsys.readouterr().err


def test_main_needs_bad_input_is_exit_two_even_in_design_mode(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(evidence, "paperclip_from_env", FakePaperclip)
    listing = tmp_path / "evidence.json"
    listing.write_text(json.dumps([{"ref": BASELINE, "needs": None}]))
    argv = ["--reviewer", REVIEWER, "--task", "CAM-10", "--evidence", str(listing)]
    assert evidence.main([*argv, "--mode", "design"]) == 2
    assert "`needs` must be a list" in capsys.readouterr().err


def test_main_verify_with_forgejo_refs_names_the_missing_url_or_token(
    monkeypatch, capsys
):
    monkeypatch.setattr(evidence, "paperclip_from_env", FakePaperclip)
    argv = ["--reviewer", REVIEWER, "--task", "CAM-10", "--ref", f"forgejo:{REPO}@0000"]
    monkeypatch.setenv("CAMPO_FORGEJO_TOKEN", "set")
    assert evidence.main([*argv, "--mode", "verify"]) == 2
    err = capsys.readouterr().err
    assert "--git-url is missing" in err
    assert "CAMPO_FORGEJO_TOKEN" not in err
    monkeypatch.delenv("CAMPO_FORGEJO_TOKEN")
    url = ["--git-url", "http://forgejo.invalid"]
    assert evidence.main([*argv, *url, "--mode", "verify"]) == 2
    err = capsys.readouterr().err
    assert "the token in CAMPO_FORGEJO_TOKEN is missing" in err
    assert "--git-url" not in err
    # Design mode keeps the row `unknown` and sends the request.
    assert evidence.main([*argv, "--mode", "design"]) == 0
    assert "| unknown |" in capsys.readouterr().out


def test_team_units_map_never_falls_back_and_checks_pulls_separately():
    teams = [
        {"id": 1, "permission": "read", "units_map": {"repo.code": "read"}},
        {"id": 2, "permission": "read", "units_map": {"repo.pulls": "read"}},
    ]
    base = {
        PERMISSION: (200, {"permission": "read"}),
        f"collaborators/{LOGIN}": (404, None),
        "teams": (200, teams),
    }
    only_code = forge(
        {
            **base,
            f"/teams/1/members/{LOGIN}": (204, {}),
            f"/teams/2/members/{LOGIN}": (404, None),
        }
    )
    res_code = evidence.check(
        checker(forgejo=only_code),
        "verify",
        [
            evidence.Evidence(f"forgejo:{REPO}@abc123"),
            evidence.Evidence(f"forgejo:{REPO}#7"),
        ],
    )
    assert [r.readable for r in res_code.rows] == [YES, NO]
    only_pulls = forge(
        {
            **base,
            f"/teams/1/members/{LOGIN}": (404, None),
            f"/teams/2/members/{LOGIN}": (204, {}),
        }
    )
    res_pulls = evidence.check(
        checker(forgejo=only_pulls),
        "verify",
        [
            evidence.Evidence(f"forgejo:{REPO}@abc123"),
            evidence.Evidence(f"forgejo:{REPO}#7"),
        ],
    )
    assert [r.readable for r in res_pulls.rows] == [NO, YES]
