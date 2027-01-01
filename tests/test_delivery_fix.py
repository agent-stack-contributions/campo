"""Only a reviewer can identify a fix for the current failure on main."""

from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from control_plane.delivery import board, merge
from tests.test_autonomous_merge import (
    AGENT,
    CONF,
    GREEN,
    HEAD,
    NOW,
    SAFE,
    SLUG,
    Board,
    Forge,
    approval,
    pull,
)

RED_MAIN = "d" * 40
FIX = f"campo:fix-main@{RED_MAIN}"


def red_forge(reviews, *, statuses=GREEN, files=SAFE, base=RED_MAIN):
    pr = pull(merge_base=base, title=FIX, body=FIX)
    forge = Forge([pr], reviews, statuses, files, main=RED_MAIN)
    forge.main_statuses = [{"id": 1, "context": "campo/check", "status": "failure"}]
    return forge


def test_only_the_reviewers_fix_lands_and_the_pause_stays_until_green(monkeypatch):
    forge = red_forge([approval(body=FIX)])
    forge._canned[0].insert(0, pull(number=6, merge_base=RED_MAIN, body=FIX))
    listing = forge.listing
    monkeypatch.setattr(
        forge,
        "listing",
        lambda path: [approval()] if "/6/reviews" in path else listing(path),
    )
    tracker = Board()
    merge.run(forge, tracker, CONF, NOW)
    assert forge.merged == [
        (f"/repos/{SLUG}/pulls/7/merge", {"Do": "merge", "head_commit_id": HEAD})
    ]
    issue = tracker.issues[f"main-red@{RED_MAIN}"]
    assert issue["status"] == "todo"
    forge.main = "e" * 40
    forge.main_statuses = [{"id": 1, "context": "campo/check", "status": "pending"}]
    merge.run(forge, tracker, CONF, NOW)
    assert len(forge.merged) == 1
    assert issue["status"] == "todo"


@pytest.mark.parametrize(
    "reviews",
    [
        [approval()],
        [approval(body=FIX), approval(id=2)],
        [approval(body=FIX, commit="a" * 40), approval("peer")],
        [approval(body=FIX, dismissed=True), approval("peer")],
        [approval(body=FIX, stale=True), approval("peer")],
        [approval(body=FIX, login=f"pc-{AGENT}"), approval()],
        [approval(body=FIX, login=merge.MERGER), approval()],
        [approval(body=FIX, state="COMMENT"), approval("peer")],
        [approval(body=FIX[:-1])],
        [approval(body=f"quoted: {FIX}")],
    ],
)
def test_a_claim_without_a_live_independent_fix_approval_is_held(reviews):
    forge = red_forge(reviews)
    merge.run(forge, Board(), CONF, NOW)
    assert not forge.merged


@pytest.mark.parametrize(
    "options",
    [{"statuses": []}, {"files": [{"filename": "mise.toml"}]}, {"base": "a" * 40}],
)
def test_fix_approval_does_not_replace_other_checks(options):
    forge = red_forge([approval(body=FIX)], **options)
    merge.run(forge, Board(), CONF, NOW)
    assert not forge.merged


def test_a_missing_main_check_never_admits_a_fix():
    forge = red_forge([approval(body=FIX)])
    forge.main_statuses = []
    merge.run(forge, Board(), CONF, NOW + timedelta(minutes=31))
    assert not forge.merged


def test_a_fix_is_held_if_main_moves_during_review(monkeypatch):
    forge = red_forge([approval(body=FIX)])
    call = forge.call

    def moved(path):
        if path.endswith("/pulls/7"):
            forge.main = "e" * 40
        return call(path)

    monkeypatch.setattr(forge, "call", moved)
    result = merge.run(forge, Board(), CONF, NOW)
    assert "main moved" in result[f"PR-7@{HEAD}"]
    assert not forge.merged


def test_an_inactive_reviewers_marker_cannot_use_another_approval(monkeypatch):
    forge = red_forge([approval(login="paused", body=FIX), approval()])
    monkeypatch.setattr(board, "inactive_logins", lambda *_: frozenset({"paused"}))
    merge.run(forge, Board(), CONF, NOW)
    assert not forge.merged


def test_pending_main_keeps_a_pause_on_page_three():
    forge = Forge([pull()], [approval()], GREEN, SAFE)
    forge.main_statuses = [{"id": 1, "context": "campo/check", "status": "pending"}]
    rows = [
        {"id": str(i), "description": f"campo:main-red@{i}", "status": "done"}
        for i in range(200)
    ]
    rows.append(
        {"id": "pause", "description": f"campo:main-red@{RED_MAIN}", "status": "todo"}
    )

    def paperclip(path):
        query = parse_qs(urlsplit(path).query)
        assert query["projectId"] == [CONF.project_id]
        assert query["q"] == [merge.PAUSE_PREFIX]
        assert query["sortField"] == ["id"]
        assert query["sortDir"] == ["asc"]
        offset = int(query.get("offset", ["0"])[0])
        limit = int(query["limit"][0])
        return rows[offset : offset + limit]

    reason, _ = merge.guard_main(forge, paperclip, CONF, NOW)
    assert "not green yet" in reason
