"""Private, locked state for queued and published platform feedback."""

from __future__ import annotations

import fcntl
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from control_plane.common.yaml_io import atomic_write_json
from control_plane.host.feedback.security import FeedbackError, fingerprints

_REVIEW_ID = re.compile(r"^[0-9a-f]{64}$")
# One hundred drafts bounds operator review work and private draft storage.
# Beyond it, new reports wait until an operator publishes or discards a draft;
# test queue-full recovery before changing this cap.
MAX_PENDING_REVIEWS = 100


class ReviewQueueFull(FeedbackError):
    """The bounded review queue cannot accept another distinct draft."""


def _timestamp(now: datetime) -> str:
    return now.astimezone(UTC).isoformat()


def _day(now: datetime) -> str:
    return now.astimezone(UTC).date().isoformat()


@dataclass(frozen=True)
class FeedbackOutcome:
    """One confirmed or uncertain GitHub write outcome."""

    title: str
    body: str
    now: datetime
    status: str
    review_id: str | None = None
    issue_number: int | None = None


class FeedbackStore:
    """Store hashes and metadata; only queued review files contain draft text."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.state_file = root / "state.json"
        self.lock_file = root / ".lock"
        self.review_dir = root / "review"

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Serialize duplicate checks and writes across service processes."""
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        descriptor = os.open(self.lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(descriptor, "r+") as handle:
            os.fchmod(handle.fileno(), 0o600)
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _load(self) -> dict[str, Any]:
        if not self.state_file.exists():
            return {"reports": []}
        try:
            value: Any = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as error:
            raise FeedbackError("feedback state could not be read") from error
        if not isinstance(value, dict) or not isinstance(value.get("reports"), list):
            raise FeedbackError("feedback state has an invalid schema")
        for report in value["reports"]:
            if not isinstance(report, dict) or not all(
                isinstance(report.get(key), str)
                for key in ("exact", "title", "status", "day", "created_at")
            ):
                raise FeedbackError("feedback state has an invalid report")
        return value

    def _save(self, value: dict[str, Any]) -> None:
        atomic_write_json(self.state_file, value, mode=0o600)

    def find_duplicate(
        self,
        state: dict[str, Any],
        exact: str,
        title: str,
        *,
        exclude_review_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Find a local exact/title match, optionally excluding its own draft."""
        for report in state["reports"]:
            if (
                exclude_review_id is not None
                and report.get("review_id") == exclude_review_id
            ):
                continue
            if report["exact"] == exact or report["title"] == title:
                return dict(report)
        return None

    def count_today(self, state: dict[str, Any], day: str) -> int:
        """Count confirmed and uncertain writes toward the daily limit.

        An uncertain write may already have created an issue, so it must consume
        the same quota as a confirmed write rather than making retries unbounded.
        """
        return sum(
            report["status"] in {"published", "unknown"} and report["day"] == day
            for report in state["reports"]
        )

    def queue_review(
        self,
        state: dict[str, Any],
        title: str,
        body: str,
        now: datetime,
    ) -> tuple[dict[str, Any], bool]:
        """Queue one clean draft, returning its record and whether it was new."""
        exact, title_hash = fingerprints(title, body)
        existing = self.find_duplicate(state, exact, title_hash)
        if existing is not None:
            return existing, False
        # Bound operator work as well as GitHub writes. The lock held by the
        # caller makes this check and the append one atomic queue operation.
        if len(self.review_ids(state, "queued")) >= MAX_PENDING_REVIEWS:
            raise ReviewQueueFull("review queue is full")
        review_id = exact
        review = {
            "review_id": review_id,
            "title": title,
            "body": body,
            "exact_fingerprint": exact,
            "title_fingerprint": title_hash,
            "status": "queued",
            "created_at": _timestamp(now),
        }
        atomic_write_json(self.review_dir / f"{review_id}.json", review, mode=0o600)
        state["reports"].append(
            {
                "exact": exact,
                "title": title_hash,
                "status": "queued",
                "day": _day(now),
                "created_at": _timestamp(now),
                "review_id": review_id,
            }
        )
        self._save(state)
        return state["reports"][-1], True

    def read_review(self, review_id: str) -> dict[str, Any]:
        """Read and authenticate one queued draft by its hash identifier."""
        return self._read_draft(review_id, ("queued",))

    def _read_draft(self, review_id: str, statuses: tuple[str, ...]) -> dict[str, Any]:
        if not isinstance(review_id, str) or not _REVIEW_ID.fullmatch(review_id):
            raise FeedbackError("invalid review identifier")
        path = self.review_dir / f"{review_id}.json"
        try:
            value: Any = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as error:
            raise FeedbackError("review draft could not be read") from error
        if not isinstance(value, dict) or value.get("review_id") != review_id:
            raise FeedbackError("review draft has an invalid schema")
        title = value.get("title")
        body = value.get("body")
        if not isinstance(title, str) or not isinstance(body, str):
            raise FeedbackError("review draft has an invalid schema")
        exact, title_hash = fingerprints(title, body)
        if (
            value.get("status") not in statuses
            or value.get("exact_fingerprint") != exact
            or value.get("title_fingerprint") != title_hash
        ):
            raise FeedbackError("review draft failed its integrity check")
        return value

    def record_outcome(self, state: dict[str, Any], outcome: FeedbackOutcome) -> None:
        """Record a published or unknown-outcome write attempt."""
        if outcome.status not in {"published", "unknown"}:
            raise ValueError("invalid feedback outcome")
        exact, title_hash = fingerprints(outcome.title, outcome.body)
        report: dict[str, Any] | None = None
        if outcome.review_id is not None:
            report = next(
                (
                    item
                    for item in state["reports"]
                    if item.get("review_id") == outcome.review_id
                ),
                None,
            )
        else:
            report = next(
                (
                    item
                    for item in state["reports"]
                    if item.get("review_id") is None
                    and item["status"] == "unknown"
                    and item["exact"] == exact
                    and item["title"] == title_hash
                ),
                None,
            )
        if report is None:
            report = {
                "exact": exact,
                "title": title_hash,
                "status": outcome.status,
                "day": _day(outcome.now),
                "created_at": _timestamp(outcome.now),
            }
            if outcome.review_id is not None:
                report["review_id"] = outcome.review_id
            state["reports"].append(report)
        update = {"status": outcome.status, "day": _day(outcome.now)}
        if outcome.status == "published":
            update["published_at"] = _timestamp(outcome.now)
        report.update(update)
        if outcome.issue_number is not None:
            report["issue_number"] = outcome.issue_number
        self._save(state)
        self._update_review_file(outcome)

    def release_outcome(self, state: dict[str, Any], outcome: FeedbackOutcome) -> None:
        """Release an unknown reservation after a definite GitHub rejection."""
        if outcome.status != "unknown":
            raise ValueError("only unknown outcomes can be released")
        if outcome.review_id is not None and not _REVIEW_ID.fullmatch(
            outcome.review_id
        ):
            raise FeedbackError("invalid review identifier")
        if outcome.review_id is None:
            exact, title_hash = fingerprints(outcome.title, outcome.body)
            report = next(
                (
                    item
                    for item in state["reports"]
                    if item.get("review_id") is None
                    and item["status"] == "unknown"
                    and item["exact"] == exact
                    and item["title"] == title_hash
                ),
                None,
            )
        else:
            report = next(
                (
                    item
                    for item in state["reports"]
                    if item.get("review_id") == outcome.review_id
                    and item["status"] == "unknown"
                ),
                None,
            )
        if report is None:
            raise FeedbackError("unknown feedback outcome is not recorded")
        if outcome.review_id is None:
            state["reports"].remove(report)
        else:
            report["status"] = "queued"
            report.pop("published_at", None)
            report.pop("issue_number", None)
        self._save(state)
        if outcome.review_id is not None:
            self._restore_review(outcome.review_id)

    def _restore_review(self, review_id: str) -> None:
        """Make a definitely rejected review draft available for operator action."""
        path = self.review_dir / f"{review_id}.json"
        try:
            review: Any = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as error:
            raise FeedbackError("review draft could not be restored") from error
        if not isinstance(review, dict) or review.get("review_id") != review_id:
            raise FeedbackError("review draft has an invalid schema")
        review["status"] = "queued"
        atomic_write_json(path, review, mode=0o600)

    def _update_review_file(self, outcome: FeedbackOutcome) -> None:
        if outcome.review_id is None:
            return
        review_path = self.review_dir / f"{outcome.review_id}.json"
        if outcome.status == "published":
            try:
                review_path.unlink()
            except FileNotFoundError:
                pass
        elif outcome.status == "unknown":
            try:
                review: Any = json.loads(review_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, ValueError) as error:
                raise FeedbackError("review draft could not be updated") from error
            if not isinstance(review, dict):
                raise FeedbackError("review draft has an invalid schema")
            review["status"] = "unknown"
            atomic_write_json(review_path, review, mode=0o600)

    def discard_review(
        self, state: dict[str, Any], review_id: str, *, reason: str
    ) -> None:
        """Close a queued draft and remove its private review file."""
        report = self._matching_review(state, review_id, "queued")
        report["status"] = "discarded"
        report["discard_reason"] = reason
        self._save(state)
        try:
            (self.review_dir / f"{review_id}.json").unlink()
        except FileNotFoundError:
            pass

    def review_ids(self, state: dict[str, Any], status: str) -> list[str]:
        """List matching review identifiers without exposing draft contents."""
        return [
            report["review_id"]
            for report in state["reports"]
            if report["status"] == status and isinstance(report.get("review_id"), str)
        ]

    def _matching_review(
        self, state: dict[str, Any], review_id: str, status: str
    ) -> dict[str, Any]:
        if not isinstance(review_id, str) or not _REVIEW_ID.fullmatch(review_id):
            raise FeedbackError("invalid review identifier")
        report: dict[str, Any] | None = next(
            (
                item
                for item in state["reports"]
                if item.get("review_id") == review_id and item["status"] == status
            ),
            None,
        )
        if report is None:
            raise FeedbackError(f"review is not {status}")
        return report

    def clear_discarded(self, review_id: str) -> None:
        with self.locked():
            state = self._load()
            report = self._matching_review(state, review_id, "discarded")
            state["reports"].remove(report)
            self._save(state)

    def _resolve_created(
        self,
        state: dict[str, Any],
        report: dict[str, Any],
        path: Path,
        issue_number: int,
        now: datetime,
    ) -> str:
        if issue_number < 1:
            raise FeedbackError("issue number must be positive")
        previous = dict(report)
        # Preserve the quota charge on the original attempt day.
        report.update(
            status="published",
            issue_number=issue_number,
            resolved_at=_timestamp(now),
        )
        self._save(state)
        try:
            path.unlink(missing_ok=True)
        except OSError as error:
            # Roll back so the report stays `unknown`, `review --status unknown`
            # still surfaces the stranded private draft, and retrying
            # `resolve --issue-number` succeeds once removal works.
            report.clear()
            report.update(previous)
            self._save(state)
            raise FeedbackError("review draft could not be removed") from error
        return str(report["status"])

    def resolve_unknown(
        self, review_id: str, issue_number: int | None, now: datetime
    ) -> str:
        with self.locked():
            state = self._load()
            report = self._matching_review(state, review_id, "unknown")
            path = self.review_dir / f"{review_id}.json"
            if issue_number is not None:
                return self._resolve_created(state, report, path, issue_number, now)
            if len(self.review_ids(state, "queued")) >= MAX_PENDING_REVIEWS:
                raise ReviewQueueFull("review queue is full")
            # The reservation may have succeeded but not the draft update.
            draft = self._read_draft(review_id, ("unknown", "queued"))
            if (
                draft["exact_fingerprint"] != review_id
                or draft["title_fingerprint"] != report["title"]
            ):
                raise FeedbackError("review does not match reservation")
            # Restore first so a failed state save still blocks publishing.
            draft["status"] = "queued"
            atomic_write_json(path, draft, mode=0o600)
            report["status"] = "queued"
            self._save(state)
            return str(report["status"])
