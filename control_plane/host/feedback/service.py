"""Host-side safety gate and review/publish state machine for agent feedback."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Protocol

from control_plane.host.feedback.config import FeedbackRuntimeConfig
from control_plane.host.feedback.security import (
    FeedbackError,
    GitHubFeedbackTransport,
    OpenIssue,
    Scanner,
    fingerprints,
    read_token,
    remote_duplicate,
    safe_findings,
    scan_draft,
    validate_draft,
)
from control_plane.host.feedback.store import (
    MAX_PENDING_REVIEWS,
    FeedbackOutcome,
    FeedbackStore,
    ReviewQueueFull,
)
from skills.field_feedback import field_feedback as field_scanner

REWRITE_INSTRUCTION = (
    "Rewrite the report generically without tenant names, hostnames, URLs, "
    "email addresses, file paths, ticket identifiers, or credentials."
)
SCAN_ERROR_INSTRUCTION = (
    "The report was not sent. Check the feedback scanner installation and "
    "configuration, then run `campo host doctor`; rewriting the text cannot "
    "bypass the scanner."
)


class FeedbackTransport(Protocol):
    """The two GitHub operations needed by the host-side safety gate."""

    def create_issue(self, repo: str, title: str, body: str) -> Mapping[str, Any]: ...

    def list_open_issues(self, repo: str) -> list[OpenIssue]: ...


TransportFactory = Callable[[], FeedbackTransport]
Clock = Callable[[], datetime]


class FeedbackService:
    """Authorize, sanitize, deduplicate, and publish one draft at a time."""

    def __init__(
        self,
        config: FeedbackRuntimeConfig,
        *,
        scanner: Scanner | None = None,
        transport_factory: TransportFactory | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.config = config
        self.store = FeedbackStore(config.state_dir)
        self.scanner = scanner
        self.transport_factory = transport_factory
        self.clock = clock or (lambda: datetime.now(UTC))

    def _transport(self) -> FeedbackTransport:
        if self.transport_factory is not None:
            return self.transport_factory()
        return GitHubFeedbackTransport(
            read_token(self.config.token_file), self.config.api_url
        )

    @staticmethod
    def _invalid(error: FeedbackError) -> dict[str, Any]:
        return {"status": "invalid", "error": str(error)}

    @staticmethod
    def _state_unavailable() -> dict[str, Any]:
        return {
            "status": "delivery_unavailable",
            "error": "state_unavailable",
            "instruction": (
                "Check the host feedback state file and service before retrying."
            ),
        }

    def _scan(self, title: str, body: str) -> dict[str, Any] | None:
        try:
            scan = scan_draft(
                title,
                body,
                self.config.denylist,
                scanner=self.scanner,
                gitleaks_executable=self.config.gitleaks_executable,
            )
        except Exception:
            return {
                "status": "rejected",
                "error": "scan_unavailable",
                "instruction": SCAN_ERROR_INSTRUCTION,
            }
        if scan.error:
            # A missing or broken scanner is an operator problem, not a reason
            # to ask an agent to rewrite the report and retry the same write.
            return {
                "status": "rejected",
                "error": "scan_unavailable",
                "findings": safe_findings(scan),
                "instruction": SCAN_ERROR_INSTRUCTION,
            }
        if not scan.clean:
            return {
                "status": "rejected",
                "error": "sensitive_data",
                "findings": safe_findings(scan),
                "instruction": REWRITE_INSTRUCTION,
            }
        return None

    def report(self, profile_id: str, title: Any, body: Any) -> dict[str, Any]:
        """Handle one agent report without returning or logging the draft."""
        if (
            not isinstance(profile_id, str)
            or profile_id not in self.config.allowed_profiles
        ):
            return {"status": "forbidden", "error": "profile_not_allowed"}
        try:
            clean_title, clean_body = validate_draft(title, body)
        except FeedbackError as error:
            return self._invalid(error)
        rejected = self._scan(clean_title, clean_body)
        if rejected is not None:
            return rejected
        exact, title_hash = fingerprints(clean_title, clean_body)
        try:
            with self.store.locked():
                state = self.store._load()
                existing = self.store.find_duplicate(state, exact, title_hash)
                if existing is not None:
                    result: dict[str, Any] = {
                        "status": "duplicate",
                        "reason": "local_fingerprint",
                    }
                    if existing.get("review_id"):
                        result["review_id"] = existing["review_id"]
                    return result
                if self.config.mode == "review":
                    try:
                        record, _created = self.store.queue_review(
                            state, clean_title, clean_body, self.clock()
                        )
                    except ReviewQueueFull:
                        return {
                            "status": "rate_limited",
                            "error": "review_queue_full",
                            "limit": MAX_PENDING_REVIEWS,
                        }
                    return {"status": "queued", "review_id": record["review_id"]}
                return self._publish_locked(
                    state, clean_title, clean_body, now=self.clock()
                )
        except (FeedbackError, OSError, ValueError):
            # State is private and may be corrupt or unreadable. Never expose
            # its contents or let that failure escape the agent endpoint.
            return self._state_unavailable()

    def _discard_locked(
        self, state: dict[str, Any], review_id: str, reason: str
    ) -> dict[str, Any] | None:
        """Close a review while holding the state lock, or return a safe error."""
        try:
            self.store.discard_review(state, review_id, reason=reason)
        except (FeedbackError, OSError, ValueError):
            return self._state_unavailable()
        return None

    def _open_duplicate_result(
        self,
        transport: FeedbackTransport,
        state: dict[str, Any],
        title: str,
        body: str,
        review_id: str | None,
    ) -> dict[str, Any] | None:
        """Return a deduplication result or a safe failure for this draft."""
        try:
            open_issues = transport.list_open_issues(self.config.repository)
        except Exception:
            return {
                "status": "rejected",
                "error": "dedupe_unavailable",
                "instruction": "Check the repository and host service before retrying.",
            }
        duplicate = remote_duplicate(open_issues, title, body)
        if duplicate is None:
            return None
        if review_id is not None:
            error = self._discard_locked(state, review_id, "open_issue")
            if error is not None:
                return error
        return {
            "status": "duplicate",
            "reason": "open_issue",
            "issue_number": duplicate.number,
        }

    def _publish_locked(
        self,
        state: dict[str, Any],
        title: str,
        body: str,
        *,
        now: datetime,
        review_id: str | None = None,
    ) -> dict[str, Any]:
        day = now.astimezone(UTC).date().isoformat()
        if self.store.count_today(state, day) >= self.config.daily_limit:
            return {
                "status": "rate_limited",
                "error": "daily_limit",
                "limit": self.config.daily_limit,
            }
        try:
            transport = self._transport()
        except (FeedbackError, OSError, ValueError):
            return {"status": "delivery_unavailable", "error": "token_unavailable"}
        duplicate_result = self._open_duplicate_result(
            transport, state, title, body, review_id
        )
        if duplicate_result is not None:
            return duplicate_result

        # Reserve the write before GitHub can create an issue. A crash or a
        # failed final save then leaves an unknown record that consumes quota.
        reservation = FeedbackOutcome(title, body, now, "unknown", review_id=review_id)
        # The public caller converts a failed save to state_unavailable. The
        # exception prevents the GitHub call below.
        self.store.record_outcome(state, reservation)
        try:
            result = transport.create_issue(self.config.repository, title, body)
            if not isinstance(result, Mapping):
                raise field_scanner.DeliveryOutcomeUnknown("unreadable issue response")
            number = result.get("number")
            if type(number) is not int:
                raise field_scanner.DeliveryOutcomeUnknown("unreadable issue number")
        except (field_scanner.DeliveryOutcomeUnknown, OSError):
            # Timeouts and connection resets are OSError subclasses and may
            # happen after GitHub creates the issue. Leave the durable
            # reservation unknown for manual verification and quota accounting.
            return {
                "status": "outcome_unknown",
                "error": "check_repository_before_retry",
            }
        except (field_scanner.FieldFeedbackError, TypeError, ValueError):
            # A definite rejection created no issue, so release the reservation.
            self.store.release_outcome(state, reservation)
            return {"status": "delivery_failed", "error": "github_rejected"}
        try:
            self.store.record_outcome(
                state,
                FeedbackOutcome(
                    title,
                    body,
                    now,
                    "published",
                    review_id=review_id,
                    issue_number=number,
                ),
            )
        except (FeedbackError, OSError, ValueError):
            return {
                "status": "outcome_unknown",
                "error": "check_repository_before_retry",
            }
        return {"status": "published", "issue_number": number}

    def publish_review(
        self, review_id: str, *, confirmed: bool = False
    ) -> dict[str, Any]:
        """Publish an exact queued draft only after explicit operator confirmation."""
        if not confirmed:
            return {"status": "confirmation_required"}
        try:
            with self.store.locked():
                try:
                    state = self.store._load()
                except (FeedbackError, OSError, ValueError):
                    return self._state_unavailable()
                record = next(
                    (
                        item
                        for item in state["reports"]
                        if item.get("review_id") == review_id
                    ),
                    None,
                )
                if record is not None and record.get("status") != "queued":
                    return {"status": "duplicate", "reason": "review_not_queued"}
                # Re-read inside the lock. Another publisher may have consumed
                # this draft while this call was waiting for the lock.
                try:
                    review = self.store.read_review(review_id)
                    title, body = validate_draft(review["title"], review["body"])
                except (FeedbackError, KeyError) as error:
                    return self._invalid(
                        error
                        if isinstance(error, FeedbackError)
                        else FeedbackError("invalid review")
                    )
                if record is None or record.get("status") != "queued":
                    return {"status": "duplicate", "reason": "review_not_queued"}
                rejected = self._scan(title, body)
                if rejected is not None:
                    return rejected
                exact, title_hash = fingerprints(title, body)
                existing = self.store.find_duplicate(
                    state, exact, title_hash, exclude_review_id=review_id
                )
                if existing is not None:
                    return {"status": "duplicate", "reason": "local_fingerprint"}
                return self._publish_locked(
                    state,
                    title,
                    body,
                    now=self.clock(),
                    review_id=review_id,
                )
        except (FeedbackError, OSError, ValueError):
            return self._state_unavailable()

    def discard_review(self, review_id: str) -> dict[str, Any]:
        """Discard one queued draft without contacting GitHub."""
        try:
            with self.store.locked():
                state = self.store._load()
                record = next(
                    (
                        item
                        for item in state["reports"]
                        if item.get("review_id") == review_id
                    ),
                    None,
                )
                if record is None or record.get("status") != "queued":
                    return {"status": "duplicate", "reason": "review_not_queued"}
                error = self._discard_locked(state, review_id, "operator")
                if error is not None:
                    return error
                return {"status": "discarded", "review_id": review_id}
        except (FeedbackError, OSError, ValueError):
            return self._state_unavailable()

    def queued_reviews(self) -> list[str]:
        """Return review IDs for the operator CLI, never draft contents."""
        return self.review_ids("queued")

    def review_ids(self, status: str) -> list[str]:
        with self.store.locked():
            return self.store.review_ids(self.store._load(), status)

    def read_review(self, review_id: str) -> dict[str, Any]:
        """Return one draft to the local operator after its integrity check."""
        return self.store.read_review(review_id)
