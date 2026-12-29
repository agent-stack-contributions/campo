"""Regression tests for the fourth host-feedback safety review."""

from __future__ import annotations

import http.client
import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from control_plane.host import config, render
from control_plane.host.feedback import bridge as feedback_cli
from control_plane.host.feedback.config import FeedbackRuntimeConfig
from control_plane.host.feedback.http import FeedbackHTTPServer
from control_plane.host.feedback.security import OpenIssue
from control_plane.host.feedback.service import FeedbackService
from skills.field_feedback import field_feedback as field_scanner
from tests.test_host_feedback import (
    ROOT,
    FakeTransport,
    _feedback,
    _service,
    _write_host,
)


class RejectOnceTransport(FakeTransport):
    """Reject one write definitely, then allow a later synthetic write."""

    def __init__(self) -> None:
        super().__init__()
        self.reject = True

    def create_issue(self, repo: str, title: str, body: str) -> dict[str, int]:
        self.calls.append(("create", repo, title, body))
        if self.reject:
            self.reject = False
            raise field_scanner.FieldFeedbackError("synthetic rejection")
        return {"number": 42}


def test_failed_reservation_save_never_calls_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = FakeTransport()
    service = _service(tmp_path, transport, mode="publish", daily_limit=1)

    def fail_save(_state: dict[str, Any]) -> None:
        raise OSError("synthetic full disk")

    monkeypatch.setattr(service.store, "_save", fail_save)
    results = [
        service.report("lead", f"Friction {index}", f"Generic report {index}.")
        for index in range(5)
    ]
    assert all(result["error"] == "state_unavailable" for result in results)
    assert not [call for call in transport.calls if call[0] == "create"]


def test_definite_rejection_releases_direct_reservation(tmp_path: Path) -> None:
    transport = RejectOnceTransport()
    service = _service(tmp_path, transport, mode="publish", daily_limit=1)
    first = service.report("lead", "First friction", "First generic report.")
    assert first["status"] == "delivery_failed"
    assert service.store._load()["reports"] == []
    second = service.report("lead", "Second friction", "Second generic report.")
    assert second["status"] == "published"
    state = service.store._load()
    assert [report["status"] for report in state["reports"]] == ["published"]
    assert service.store.count_today(state, "2026-01-01") == 1
    assert len([call for call in transport.calls if call[0] == "create"]) == 2


def test_definite_rejection_restores_queued_review(tmp_path: Path) -> None:
    transport = RejectOnceTransport()
    service = _service(tmp_path, transport)
    queued = service.report("lead", "Platform friction", "The bridge times out.")
    review_id = queued["review_id"]
    first = service.publish_review(review_id, confirmed=True)
    assert first["status"] == "delivery_failed"
    assert service.queued_reviews() == [review_id]
    assert service.read_review(review_id)["status"] == "queued"
    second = service.publish_review(review_id, confirmed=True)
    assert second["status"] == "published"


def test_discard_frees_a_full_queue_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("control_plane.host.feedback.store.MAX_PENDING_REVIEWS", 1)
    service = _service(tmp_path, FakeTransport())
    queued = service.report("lead", "First friction", "First generic report.")
    assert (
        service.report("lead", "Second friction", "Second generic report.")["status"]
        == "rate_limited"
    )
    assert service.discard_review(queued["review_id"])["status"] == "discarded"
    assert service.queued_reviews() == []
    assert not (service.store.review_dir / f"{queued['review_id']}.json").exists()
    assert (
        service.report("lead", "Third friction", "Third generic report.")["status"]
        == "queued"
    )


def test_open_duplicate_closes_review_and_frees_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("control_plane.host.feedback.store.MAX_PENDING_REVIEWS", 1)
    existing = OpenIssue(7, "Platform friction", "The bridge times out.")
    service = _service(tmp_path, FakeTransport([existing]))
    queued = service.report("lead", "Platform friction", "The bridge times out.")
    review_id = queued["review_id"]
    assert (
        service.report("lead", "Other friction", "Other generic report.")["status"]
        == "rate_limited"
    )
    result = service.publish_review(review_id, confirmed=True)
    assert result["status"] == "duplicate"
    assert result["reason"] == "open_issue"
    assert service.queued_reviews() == []
    assert not (service.store.review_dir / f"{review_id}.json").exists()
    assert (
        service.report("lead", "Other friction", "Other generic report.")["status"]
        == "queued"
    )


def test_operator_discard_command(tmp_path: Path) -> None:
    loaded = config.load(_write_host(tmp_path, _feedback(tmp_path)))
    rendered = render.render_all(loaded, systemd_dir=tmp_path / "units", repo_root=ROOT)
    runtime_path = Path(rendered["feedback_runtime"])
    runtime = FeedbackRuntimeConfig.from_manifest(runtime_path)
    service = FeedbackService(
        runtime,
        scanner=lambda _text: field_scanner.ScanResult(),
        transport_factory=FakeTransport,
        clock=lambda: datetime(2026, 1, 1, tzinfo=UTC),
    )
    queued = service.report("lead", "Platform friction", "The bridge times out.")
    assert (
        feedback_cli.main(
            [
                "discard",
                "--runtime",
                str(runtime_path),
                "--review-id",
                queued["review_id"],
            ]
        )
        == 0
    )
    assert service.queued_reviews() == []


def _escaped_report(tmp_path: Path, character: str) -> None:
    service = _service(tmp_path, FakeTransport())
    server = FeedbackHTTPServer("127.0.0.1", 0, service)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        raw = json.dumps(
            {"title": "Platform friction", "body": character * 20_000},
            ensure_ascii=True,
        )
        assert len(raw.encode("utf-8")) > 65_536
        connection = http.client.HTTPConnection(
            "127.0.0.1", server.server_port, timeout=5
        )
        connection.request(
            "POST",
            "/report_platform_issue/lead",
            body=raw,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer synthetic-capability",
            },
        )
        response = connection.getresponse()
        payload = json.loads(response.read())
        assert response.status == 200
        assert payload["status"] == "queued"
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("character", ["é", "😀"])
def test_schema_valid_escaped_non_ascii_body_is_accepted(
    tmp_path: Path, character: str
) -> None:
    _escaped_report(tmp_path, character)
