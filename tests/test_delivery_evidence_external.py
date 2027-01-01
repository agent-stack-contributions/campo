"""Reviewer access to external evidence, through the ordinary report path."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from control_plane.delivery import evidence, evidence_external
from control_plane.delivery.evidence_forgejo import NO, UNKNOWN, YES
from tests.test_delivery_evidence import OWNER, REVIEWER, FakePaperclip, checker

REV = "a" * 40
RESOURCE = "https://git.example/team/pr/7"
REF = f"external:git:{RESOURCE}@{REV}"
COMMENTS = "/api/issues/task-id/comments"
RUNS = "/api/issues/task-id/runs"
NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(evidence_external, "_now", lambda: NOW + timedelta(minutes=1))


def comment(created: datetime = NOW, **fields: Any) -> dict[str, Any]:
    stamp = created.isoformat()
    body = {
        "version": 1,
        "provider": "git",
        "resource": RESOURCE,
        "source_revision": REV,
        "reviewer_agent_id": REVIEWER,
        "observed_at": stamp,
        "verdict": YES,
    }
    return {
        "issueId": "task-id",
        "authorType": "agent",
        "authorAgentId": REVIEWER,
        "authorUserId": None,
        "origin": "comment",
        "deletedAt": None,
        "createdByRunId": "run",
        "updatedAt": stamp,
        "createdAt": stamp,
        "body": json.dumps(body | fields),
    }


def task(*comments: dict[str, Any], agent: str = REVIEWER) -> FakePaperclip:
    return FakePaperclip(
        {COMMENTS: list(comments), RUNS: [{"runId": "run", "agentId": agent}]}
    )


def report(pc: FakePaperclip, ref: str = REF) -> evidence.Report:
    return evidence.check(checker(pc), evidence.VERIFY, [evidence.Evidence(ref)])


def test_author_can_open_pr_but_reviewer_can_only_open_packet():
    pc = task(comment() | {"authorAgentId": OWNER}, comment(verdict=NO))
    items = evidence.evidence_from([REF, "paperclip:CAM-10/documents/packet"])
    result = evidence.check(checker(pc), evidence.VERIFY, items)
    assert [row.readable for row in result.rows] == [NO, YES]
    assert not result.dispatch
    assert evidence.check(checker(pc), evidence.DESIGN, items).dispatch
    assert all(method == "GET" for method, _ in pc.calls)


@pytest.mark.parametrize(
    "changes",
    [
        {"authorAgentId": OWNER, "derivedAuthorAgentId": REVIEWER},
        {"issueId": "other"},
        {"authorType": "user"},
        {"authorUserId": "board"},
        {"origin": "fast_response"},
        {"createdByRunId": None, "derivedCreatedByRunId": "run"},
        {"deletedAt": "deleted"},
        {"updatedAt": "edited"},
        {"body": "quoted: " + comment()["body"]},
        {"body": comment()["body"] + comment()["body"]},
    ],
)
def test_unverified_comment_warns(changes):
    result = report(task(comment() | changes))
    assert result.dispatch
    assert result.preliminary
    assert result.unknown[0].reason


@pytest.mark.parametrize(
    "fields",
    [
        {"reviewer_agent_id": OWNER},
        {"source_revision": "b" * 40},
        {"resource": "other"},
        {"provider": "ci"},
        {"version": True},
        {"verdict": "ok"},
        {"verdict": UNKNOWN},
        {"observed_at": NOW.replace(tzinfo=None).isoformat()},
        {"observed_at": (NOW + timedelta(minutes=3)).isoformat()},
        {"observed_at": (NOW - timedelta(minutes=61)).isoformat()},
    ],
)
def test_wrong_or_inconclusive_observation(fields):
    assert report(task(comment(**fields))).unknown


def test_run_must_be_confirmed_on_task():
    pc = task(comment(), agent=OWNER)
    assert report(pc).unknown
    pc.paths[RUNS] = 403
    assert report(pc).unknown
    pc.paths[COMMENTS] = 500
    assert report(pc).unknown


def test_observation_too_far_after_posting():
    assert report(
        task(comment(NOW - timedelta(minutes=6), observed_at=NOW.isoformat()))
    ).unknown


@pytest.mark.parametrize("verdict", [YES, NO])
def test_expired_result_names_previous_answer(verdict):
    result = report(task(comment(NOW - timedelta(hours=25), verdict=verdict)))
    assert f"last answer was {verdict}" in result.unknown[0].reason


@pytest.mark.parametrize(
    ("latest", "expected"),
    [
        (comment(verdict=NO), NO),
        (comment(version=2), UNKNOWN),
        (comment(verdict=NO) | {"deletedAt": NOW.isoformat(), "body": ""}, UNKNOWN),
        (comment() | {"updatedAt": "edited"}, UNKNOWN),
        (
            comment(source_revision="b" * 40)
            | {"updatedAt": (NOW + timedelta(seconds=1)).isoformat()},
            UNKNOWN,
        ),
        (
            comment()
            | {
                "body": "edited away",
                "updatedAt": (NOW + timedelta(seconds=1)).isoformat(),
            },
            UNKNOWN,
        ),
    ],
)
def test_newest_match_decides_even_when_invalid(latest, expected):
    old = comment(NOW - timedelta(minutes=10))
    for comments in [(old, latest), (latest, old)]:
        assert report(task(*comments)).rows[0].readable == expected


def test_new_result_after_deletion_counts():
    old = comment(NOW - timedelta(minutes=10)) | {
        "deletedAt": NOW.isoformat(),
        "body": "",
    }
    assert report(task(old, comment())).rows[0].readable == YES


def test_fenced_yes_does_not_remove_internet_need_and_snapshot_is_per_report():
    item = comment()
    item["body"] = "```json\n" + item["body"] + "\n```"
    pc = task(item)
    check = checker(pc)
    items = evidence.evidence_from([REF, {"ref": REF, "needs": ["internet"]}])
    result = evidence.check(check, evidence.VERIFY, items)
    assert [r.readable for r in result.rows] == [YES, YES]
    assert not result.dispatch
    assert result.holding == (result.rows[1],)
    assert pc.calls.count(("GET", COMMENTS)) == pc.calls.count(("GET", RUNS)) == 1
    pc.paths[COMMENTS] = [comment(verdict=NO)]
    assert evidence.check(check, evidence.VERIFY, items).rows[0].readable == NO


def test_last_at_and_long_commit():
    resource = RESOURCE + "/artifact@7"
    rev = "F" * 64
    assert (
        report(
            task(comment(resource=resource, source_revision=rev)),
            f"external:git:{resource}@{rev}",
        )
        .rows[0]
        .readable
        == YES
    )


@pytest.mark.parametrize(
    "target",
    [
        "secret@main",
        "secret@abc123",
        f"pr?key=secret@{REV}",
        f"pr#secret@{REV}",
        f"https://user:secret@host/pr@{REV}",
        f"x-token:secret@git.example/team/pr/7@{REV}",
        f"https:/user:secret@host/pr@{REV}",
        f"https:user:secret@host/pr@{REV}",
        f"pr|secret@{REV}",
        f"pr`secret@{REV}",
        f"pr secret@{REV}",
        f"secret@{REV} ",
    ],
)
def test_refused_reference_not_printed(target):
    pc = task()
    items = evidence.evidence_from(
        ["external:git:" + target, {"ref": "external:git:" + target}]
    )
    result = evidence.check(checker(pc), evidence.VERIFY, items)
    assert result.rows == result.unknown
    assert "secret" not in evidence.markdown(result) + json.dumps(result.as_dict())
    assert ("GET", COMMENTS) not in pc.calls


def test_ambiguous_results_do_not_count():
    assert report(task(comment(), comment(verdict=NO))).unknown
    for prefix in ['{"version":2,', '{"extra":NaN,']:
        body = prefix + comment()["body"][1:]
        assert report(task(comment() | {"body": body})).unknown
