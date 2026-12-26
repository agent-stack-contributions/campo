"""Owner limits for CAM-832 held-run recovery."""

from datetime import datetime, timedelta
from typing import Any

from control_plane.clients.http import ClientError
from control_plane.routing import recovery
from tests.test_limit_recovery import (
    NOW,
    RecoveryDesk,
    failed_run,
    held_issue,
    ready_agent,
    stamp,
    structured,
)


def at(minutes: int) -> datetime:
    return NOW + timedelta(minutes=minutes)


def run_with_reset(ident: str, reset: datetime, finished: datetime) -> dict[str, Any]:
    return failed_run(
        ident,
        error=structured(int(reset.timestamp())),
        finished=finished,
    )


def release_note(
    run_id: str, reset: datetime, issue: str = "issue-1"
) -> dict[str, str]:
    marker = f"campo:limit-recovery:{issue}:{run_id}:reset={stamp(reset)}"
    return {"body": f"Recovery released.\n\n<!-- {marker} -->"}


def reconcile(
    desk: RecoveryDesk, runs: list[dict[str, Any]], **kwargs: Any
) -> dict[str, str]:
    return recovery.reconcile_limits(
        desk,
        runs,
        [ready_agent()],
        NOW,
        reconciler=desk,
        **kwargs,
    )


def test_a_future_reset_stays_held() -> None:
    run = run_with_reset("run-future", at(5), at(-10))
    desk = RecoveryDesk(held_issue(run["id"]), [run])
    assert reconcile(desk, [run]) == {}
    assert desk.writes == []
    assert desk.issue["activeRecoveryAction"] is not None


def test_a_non_failed_run_cannot_release_a_hold() -> None:
    run = failed_run()
    run["status"] = "succeeded"
    desk = RecoveryDesk(held_issue(run["id"]), [run])
    assert reconcile(desk, [run]) == {}
    assert desk.writes == []
    assert desk.issue["activeRecoveryAction"] is not None


def test_one_release_per_held_run() -> None:
    run = failed_run()
    desk = RecoveryDesk(held_issue(run["id"]), [run])
    assert reconcile(desk, [run]) == {"recovery:issue-1": "released:mixed"}
    desk.issue.update(held_issue(run["id"]))
    assert reconcile(desk, [run]) == {"recovery:issue-1": "already-restored"}
    assert (
        len([row for row in desk.comments if "campo:limit-recovery" in row["body"]])
        == 1
    )
    assert len([row for row in desk.writes if row[0] == "resolve"]) == 1


def test_a_reheld_task_waits_for_a_later_reset() -> None:
    previous_reset = at(-120)
    previous = run_with_reset("run-old", previous_reset, at(-180))
    current = run_with_reset("run-new", previous_reset, at(-60))
    desk = RecoveryDesk(held_issue(current["id"]), [previous, current])
    desk.comments = [release_note(previous["id"], previous_reset)]
    assert reconcile(desk, [previous, current]) == {
        "recovery:issue-1": "held:awaiting-next-reset"
    }
    assert desk.writes == []
    assert desk.issue["activeRecoveryAction"] is not None


def test_a_later_reset_can_release_a_reheld_task() -> None:
    previous_reset = at(-120)
    current_reset = at(-60)
    previous = run_with_reset("run-old", previous_reset, at(-180))
    current = run_with_reset("run-new", current_reset, at(-30))
    desk = RecoveryDesk(held_issue(current["id"]), [previous, current])
    desk.comments = [release_note(previous["id"], previous_reset)]
    assert reconcile(desk, [previous, current]) == {
        "recovery:issue-1": "released:mixed"
    }
    assert (
        len([row for row in desk.comments if "campo:limit-recovery" in row["body"]])
        == 2
    )


def test_after_three_releases_the_task_stays_with_the_owner() -> None:
    current = run_with_reset("run-new", at(-1), at(-10))
    desk = RecoveryDesk(held_issue(current["id"]), [current])
    desk.comments = [
        release_note(f"run-old-{number}", at(-180 + number * 30)) for number in range(3)
    ]
    assert reconcile(desk, [current]) == {"recovery:issue-1": "held:owner-review"}
    assert desk.writes == []
    assert desk.issue["activeRecoveryAction"] is not None


def test_the_routing_setting_can_turn_recovery_off() -> None:
    run = failed_run()
    desk = RecoveryDesk(held_issue(run["id"]), [run])
    assert reconcile(desk, [run], enabled=False) == {}
    assert desk.writes == []
    assert desk.issue["activeRecoveryAction"] is not None


def test_unreadable_release_history_fails_closed() -> None:
    class HistoryFailureDesk(RecoveryDesk):
        def __call__(
            self, path: str, body: Any = None, method: str | None = None
        ) -> Any:
            if path.endswith("/comments") and body is None:
                raise ClientError("GET", path, 500)
            return super().__call__(path, body, method)

    run = failed_run()
    desk = HistoryFailureDesk(held_issue(run["id"]), [run])
    assert reconcile(desk, [run]) == {"recovery:issue-1": "held:history-unknown"}
    assert desk.writes == []
    assert desk.issue["activeRecoveryAction"] is not None


def test_recovery_does_not_call_limit_credit_or_budget_apis() -> None:
    class NoSpendingDesk(RecoveryDesk):
        def __call__(
            self, path: str, body: Any = None, method: str | None = None
        ) -> Any:
            lowered = path.lower()
            assert not any(
                word in lowered for word in ("billing", "budget", "credit", "/limits")
            )
            return super().__call__(path, body, method)

    run = failed_run()
    desk = NoSpendingDesk(held_issue(run["id"]), [run])
    assert reconcile(desk, [run]) == {"recovery:issue-1": "released:mixed"}
    assert (
        len([row for row in desk.comments if "campo:limit-recovery" in row["body"]])
        == 1
    )


def test_a_comment_failure_prevents_resolution() -> None:
    class CommentFailureDesk(RecoveryDesk):
        def __call__(
            self, path: str, body: Any = None, method: str | None = None
        ) -> Any:
            if (
                path.endswith("/comments")
                and body is not None
                and not body.get("resume")
            ):
                raise ClientError("POST", path, 500)
            return super().__call__(path, body, method)

    run = failed_run()
    desk = CommentFailureDesk(held_issue(run["id"]), [run])
    assert reconcile(desk, [run]) == {"recovery:issue-1": "held:comment-failed"}
    assert not [row for row in desk.writes if row[0] == "resolve"]
    assert desk.issue["activeRecoveryAction"] is not None


def test_a_resume_failure_still_leaves_the_release_comment() -> None:
    class ResumeFailureDesk(RecoveryDesk):
        def __call__(
            self, path: str, body: Any = None, method: str | None = None
        ) -> Any:
            if path.endswith("/comments") and body is not None and body.get("resume"):
                raise ClientError("POST", path, 500)
            return super().__call__(path, body, method)

    run = failed_run()
    desk = ResumeFailureDesk(held_issue(run["id"]), [run])
    assert reconcile(desk, [run]) == {"recovery:issue-1": "released:resume-failed"}
    assert (
        len([row for row in desk.comments if "campo:limit-recovery" in row["body"]])
        == 1
    )
    assert desk.issue["activeRecoveryAction"] is None
