"""Operator recovery uses only local state, never another GitHub write."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from control_plane.host import config, render
from control_plane.host.feedback.bridge import main
from control_plane.host.feedback.config import FeedbackRuntimeConfig
from control_plane.host.feedback.service import FeedbackService
from control_plane.host.feedback.store import FeedbackOutcome
from skills.field_feedback import field_feedback as scanner
from tests.test_host_feedback import ROOT, FakeTransport, _feedback, _write_host


@pytest.fixture
def draft(tmp_path: Path) -> tuple[FeedbackService, list[str], str]:
    loaded = config.load(_write_host(tmp_path, _feedback(tmp_path)))
    rendered = render.render_all(loaded, systemd_dir=tmp_path / "units", repo_root=ROOT)
    runtime = Path(rendered["feedback_runtime"])
    service = FeedbackService(
        FeedbackRuntimeConfig.from_manifest(runtime),
        scanner=lambda _text: scanner.ScanResult(),
        transport_factory=FakeTransport,
        clock=lambda: datetime(2026, 1, 1, tzinfo=UTC),
    )
    queued = service.report("lead", "Platform friction", "The bridge times out.")
    return service, ["--runtime", str(runtime)], queued["review_id"]


def reserve(service: FeedbackService, review_id: str) -> None:
    review = service.read_review(review_id)
    outcome = FeedbackOutcome(
        review["title"], review["body"], service.clock(), "unknown", review_id
    )
    with service.store.locked():
        service.store.record_outcome(service.store._load(), outcome)


def test_confirm_issue(
    draft: tuple[FeedbackService, list[str], str], capsys: pytest.CaptureFixture[str]
) -> None:
    service, runtime, rid = draft
    reserve(service, rid)
    assert main(["review", *runtime, "--status", "unknown"]) == 0
    assert json.loads(capsys.readouterr().out) == [rid]
    args = [*runtime, "--review-id", rid, "--confirm", "CONFIRM"]
    assert main(["clear-discarded", *args]) != 0
    assert main(["resolve", *args, "--issue-number", "0"]) != 0
    assert main(["resolve", *args, "--issue-number", "42"]) == 0
    state = service.store._load()
    assert service.store.count_today(state, "2026-01-01") == 1
    assert state["reports"][0]["issue_number"] == 42
    assert state["reports"][0]["status"] == "published"
    assert not (service.store.review_dir / f"{rid}.json").exists()
    assert main(["resolve", *args, "--not-created"]) != 0
    assert main(["clear-discarded", *args]) != 0
    assert (
        service.report("lead", "Platform friction", "Other details.")["status"]
        == "duplicate"
    )


@pytest.mark.parametrize("interrupted", [False, True])
def test_requeue(
    draft: tuple[FeedbackService, list[str], str],
    interrupted: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, runtime, rid = draft
    path = service.store.review_dir / f"{rid}.json"
    original = path.read_bytes()
    reserve(service, rid)
    if interrupted:
        path.write_bytes(original)
    args = ["resolve", *runtime, "--review-id", rid, "--not-created"]
    with pytest.raises(SystemExit):
        main(args)
    args.extend(["--confirm", "CONFIRM"])
    with monkeypatch.context() as patch:
        patch.setattr("control_plane.host.feedback.store.MAX_PENDING_REVIEWS", 0)
        assert main(args) != 0
    assert service.review_ids("unknown") == [rid]
    assert main(args) == 0
    assert service.queued_reviews() == [rid]
    assert service.store.count_today(service.store._load(), "2026-01-01") == 0
    assert service.publish_review(rid, confirmed=True)["status"] == "published"


def test_clear_discarded(draft: tuple[FeedbackService, list[str], str]) -> None:
    service, runtime, rid = draft
    args = ["clear-discarded", *runtime, "--review-id", rid, "--confirm", "CONFIRM"]
    assert main(args) != 0
    service.discard_review(rid)
    assert service.review_ids("discarded") == [rid]
    assert (
        service.report("lead", "Platform friction", "Other details.")["status"]
        == "duplicate"
    )
    assert main(args) == 0
    assert main(args) != 0
    assert (
        service.report("lead", "Platform friction", "Other details.")["status"]
        == "queued"
    )


def test_confirm_issue_rolls_back_when_draft_unlink_fails(
    draft: tuple[FeedbackService, list[str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, runtime, rid = draft
    reserve(service, rid)
    draft_path = service.store.review_dir / f"{rid}.json"
    args = [
        "resolve",
        *runtime,
        "--review-id",
        rid,
        "--issue-number",
        "42",
        "--confirm",
        "CONFIRM",
    ]
    real_unlink = Path.unlink

    def fail_draft_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == draft_path:
            raise PermissionError("locked")
        real_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_draft_unlink)
        assert main(args) != 0

    state = service.store._load()
    assert service.review_ids("unknown") == [rid]
    assert state["reports"][0]["status"] == "unknown"
    assert "issue_number" not in state["reports"][0]
    assert "resolved_at" not in state["reports"][0]
    assert draft_path.exists()

    assert main(args) == 0
    state = service.store._load()
    assert state["reports"][0]["status"] == "published"
    assert state["reports"][0]["issue_number"] == 42
    assert service.store.count_today(state, "2026-01-01") == 1
    assert not draft_path.exists()
