"""Exercise the site timer with a disposable database and synthetic traffic."""

from dataclasses import replace
from unittest.mock import create_autospec

import pytest

from control_plane.delivery import releases as r

C = r.Candidate("new", ["a", "b"], ["buyers"], "Sam", False, False, False)
PLAN = r.Plan(C, "good", "Lee", {"errors": [0, 1]}, {"sales": [90, 5]}, 100, 60)
ALLOW = r.Authority(C, permitted=True, held=False)


def test_scope_and_human_boundaries():
    assert not r.boundary(C, ALLOW)
    assert r.boundary(C, r.Authority(C))
    assert r.boundary(C, replace(ALLOW, held=True, human="Lee"))
    assert r.boundary(C, replace(ALLOW, protected_users=("buyers",)))
    for c in (replace(C, uncertain=True), replace(C, irreversible=True)):
        grant = replace(ALLOW, scope=c, impact_checker="Lee")
        assert r.boundary(c, grant)
        assert not r.boundary(c, replace(grant, human="Kim"))
    shared = replace(C, shared=True)
    grant = replace(ALLOW, scope=shared, impact_checker="Sam")
    assert r.boundary(shared, grant)
    independent = replace(grant, impact_checker="Lee")
    assert not r.boundary(shared, independent)
    assert r.boundary(replace(shared, changes=["a"]), independent)
    assert r.boundary(replace(shared, users=["others"]), independent)


@pytest.fixture
def timer(tmp_path, monkeypatch):
    site = create_autospec(r.Site, instance=True)
    site.authority.return_value = ALLOW
    site.receipt.return_value = "applied"
    clock = [1000]
    monkeypatch.setattr("control_plane.delivery.releases.time.time", lambda: clock[0])

    def tick(plan=None):
        return r.Monitor(tmp_path / "target.db", site).tick(plan)

    tick(PLAN)
    return tick, site, clock


def test_business_failure_stops_expansion_and_checks_recovery(timer):
    tick, site, clock = timer
    assert tick().phase == "reconcile"
    assert tick().due == 1060
    tick()
    site.observe.assert_not_called()
    clock[0] = 1060
    site.observe.return_value = r.Reading(
        "deploy:new", 1000, 110, {"errors": 0, "sales": 30}
    )
    failed = tick()
    assert failed.phase == "rollback"
    with pytest.raises(ValueError, match="Resolve"):
        tick(replace(PLAN, candidate=replace(C, artifact="next")))
    site.recovery_allowed.return_value = False
    assert tick().reason == "Recovery held"
    site.notify.assert_called_once_with("rollback:new", "Lee", failed.failure)
    assert "sales" in failed.failure
    site.request.assert_called_once_with("deploy:new", PLAN)
    site.recovery_allowed.return_value = True
    tick()
    site.request.assert_called_with("rollback:new", PLAN)
    assert tick().due == 1120
    clock[0] = 1120
    assert tick().phase == "verify"  # stale reading for the failed artifact
    site.observe.return_value = r.Reading(
        "rollback:new", 1060, 150, {"errors": 0, "sales": 91}
    )
    assert tick().phase == "recovered"
    assert tick(PLAN).phase == "recovered"
    assert tick() is None
    assert site.request.call_count == 2


def test_lost_receipt_and_low_traffic(timer):
    tick, site, clock = timer
    site.request.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        tick()
    site.receipt.return_value = "unknown"
    assert tick().phase == "reconcile"
    assert tick(PLAN).phase == "reconcile"
    site.receipt.return_value = "applied"
    assert tick().phase == "verify"
    clock[0] = 1060
    values: dict[str, float] = {"errors": 0, "sales": 91}
    site.observe.return_value = r.Reading("deploy:new", 1000, 2, values)
    assert tick().due == 1120
    clock[0] = 1120
    site.observe.return_value = r.Reading("deploy:new", 1000, 110, {"errors": 0})
    assert tick().phase == "verify"
    clock[0] = 1180
    site.observe.return_value = r.Reading("deploy:new", 1000, 110, values)
    assert tick().phase == "accepted"
    site.request.assert_called_once()


def test_retry_rechecks_current_hold(timer):
    tick, site, _ = timer
    tick()
    site.receipt.return_value = "absent"
    assert tick().phase == "deploy"
    site.authority.return_value = replace(ALLOW, held=True)
    assert tick().reason
    site.request.assert_called_once()
    with pytest.raises(ValueError, match="replace"):
        tick(replace(PLAN, owner="other"))


def test_failed_recovery_escalates_without_looping(timer):
    tick, site, clock = timer
    site.recovery_allowed.return_value = True
    for action in ("deploy", "rollback"):
        tick()
        since = tick().since
        clock[0] += 60
        site.observe.return_value = r.Reading(
            action + ":new", since, 120, {"errors": 3, "sales": 90}
        )
        tick()
    assert tick().phase == "stopped"
    site.notify.assert_called_with(
        "rollback:new:failed", "Lee", "errors: 3 outside 0 +/- 1"
    )
    assert tick().phase == "stopped"
    assert site.request.call_count == 2


def test_boundary_strips_padded_user_names():
    padded = replace(C, users=[" buyers "])
    grant = replace(ALLOW, scope=padded, protected_users=("buyers",))
    assert r.boundary(padded, grant) == "Needs a human decision"
    assert (
        r.boundary(C, replace(ALLOW, protected_users=(" buyers ",)))
        == "Needs a human decision"
    )


@pytest.mark.parametrize(
    ("plan", "pattern"),
    [
        (replace(PLAN, candidate=replace(C, changes=[])), "padding whitespace"),
        (replace(PLAN, candidate=replace(C, users=[])), "padding whitespace"),
        (replace(PLAN, candidate=replace(C, artifact=" new")), "padding whitespace"),
        (replace(PLAN, candidate=replace(C, artifact="new ")), "padding whitespace"),
        (replace(PLAN, previous=" good"), "padding whitespace"),
        (replace(PLAN, owner="Lee "), "padding whitespace"),
        (replace(PLAN, candidate=replace(C, author=" Sam")), "padding whitespace"),
        (replace(PLAN, candidate=replace(C, changes=[" a"])), "padding whitespace"),
        (replace(PLAN, candidate=replace(C, users=["buyers "])), "padding whitespace"),
        (replace(PLAN, previous="new"), "distinct recovery artifact"),
        (replace(PLAN, service={}), "distinct recovery artifact"),
        (replace(PLAN, business={}), "distinct recovery artifact"),
        (replace(PLAN, service={" errors": [0, 1]}), "Invalid baseline"),
        (replace(PLAN, business={"sales ": [90, 5]}), "Invalid baseline"),
        (
            replace(PLAN, service={"shared": [0, 1]}, business={"shared": [90, 5]}),
            "distinct signal names",
        ),
        (replace(PLAN, minimum_samples=0), "positive sample"),
        (replace(PLAN, minimum_samples=True), "positive sample"),
        (replace(PLAN, window_seconds=False), "positive sample"),
        (replace(PLAN, service={"errors": [float("nan"), 1]}), "Invalid baseline"),
        (replace(PLAN, business={"sales": [90, float("inf")]}), "Invalid baseline"),
        (replace(PLAN, service={"errors": [0, -1]}), "Invalid baseline"),
    ],
)
def test_plan_validate_rejects_invalid_and_padded_inputs(plan, pattern):
    with pytest.raises(ValueError, match=pattern):
        plan.validate()


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_assess_waits_on_non_finite_signal_values(bad):
    reading = r.Reading("deploy:new", 1000, 150, {"errors": bad, "sales": 90})
    verdict, reason = r.assess(PLAN, reading)
    assert verdict == "wait"
    assert "errors" in reason


def test_rollback_proceeds_when_notify_fails_and_retries_later(timer):
    tick, site, clock = timer
    tick()
    tick()
    clock[0] = 1060
    site.observe.return_value = r.Reading(
        "deploy:new", 1000, 120, {"errors": 0, "sales": 30}
    )
    failed = tick()
    assert failed.phase == "rollback"
    site.recovery_allowed.return_value = True
    site.notify.side_effect = RuntimeError("alerting outage")
    status = tick()
    assert status.phase == "reconcile"
    assert status.notified is False
    site.request.assert_called_with("rollback:new", PLAN)
    site.notify.side_effect = None
    assert tick().notified is True
    assert site.notify.call_count == 2
    site.notify.assert_called_with("rollback:new", "Lee", failed.failure)


def test_failed_deploy_and_rollback_receipts_escalate_and_retry_notify(tmp_path):
    site = create_autospec(r.Site, instance=True)
    site.authority.return_value = ALLOW
    site.receipt.return_value = "failed"
    monitor = r.Monitor(tmp_path / "deploy.db", site)

    def step(plan=None):
        status = monitor.tick(plan)
        assert status is not None
        return status

    step(PLAN)
    step()
    assert step().phase == "escalate"
    site.notify.side_effect = RuntimeError("pager down")
    with pytest.raises(RuntimeError, match="pager down"):
        step()
    site.notify.side_effect = None
    assert step().phase == "stopped"
    site.notify.assert_called_with(
        "deploy:new:failed",
        "Lee",
        "deploy failed; inspect the target before continuing",
    )
    with pytest.raises(ValueError, match="padding"):
        monitor.resolve(" new ")
    with pytest.raises(ValueError, match="Unknown"):
        monitor.resolve("missing")
    resolved = monitor.resolve("new", "Inspected and cleared")
    assert resolved.phase == "resolved"
    assert resolved.reason == "Inspected and cleared"
    assert monitor.resolve("new").phase == "resolved"
    assert step(PLAN).phase == "resolved"
    next_plan = replace(PLAN, candidate=replace(C, artifact="v2"))
    assert step(next_plan).phase == "deploy"
    with pytest.raises(ValueError, match="Only a stopped"):
        monitor.resolve("v2")


def test_failed_rollback_receipt_escalates_with_rollback_key(timer):
    tick, site, clock = timer
    tick()
    tick()
    clock[0] = 1060
    site.observe.return_value = r.Reading(
        "deploy:new", 1000, 120, {"errors": 0, "sales": 30}
    )
    tick()
    site.recovery_allowed.return_value = True
    tick()
    site.receipt.return_value = "failed"
    assert tick().phase == "escalate"
    assert tick().phase == "stopped"
    site.notify.assert_called_with(
        "rollback:new:failed",
        "Lee",
        "rollback failed; inspect the target before continuing",
    )
