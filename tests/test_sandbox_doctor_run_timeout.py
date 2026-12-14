"""Check how doctor reports managed worker run limits."""

from control_plane.sandbox import doctor
from control_plane.sandbox.doctor_checks import run_timeout_results


def test_doctor_reports_saved_run_limits_and_flags_unset_legacy_limits():
    def agent(name, state, config):
        return {
            "id": name.lower(),
            "name": name,
            "lifecycleState": state,
            "adapterConfig": config,
        }

    report = doctor.render(
        run_timeout_results(
            [
                agent("Native", "ready", {"managedProfile": True, "timeoutSec": 14400}),
                agent(
                    "Override", "ready", {"managedProfile": True, "timeoutSec": 5400}
                ),
                agent("Legacy", "ready", {"managedProfile": True}),
                agent("Pending", "preparing", {"managedProfile": True}),
                agent("Other", "ready", {"timeoutSec": 600}),
            ]
        )
    )
    assert "PASS paperclip run timeout for Native (native): 14400 s" in report
    assert "PASS paperclip run timeout for Override (override): 5400 s" in report
    assert "FAIL paperclip run timeout for Legacy (legacy)" in report
    assert "adapter fallback" in report
    assert "1 of 3 checks failed" in report
