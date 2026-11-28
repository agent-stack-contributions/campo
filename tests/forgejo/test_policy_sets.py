"""Native identity-list ordering must not hide drift or prevent admission."""

from .test_delivery import ROUTE


def test_native_identity_order_is_not_policy_drift(forge):
    options = {
        "reviewers": ["fixture-reviewer", "fixture-outsider"],
        "protected_paths": [".forgejo/**"],
    }
    forge.policy(options)
    status, before = forge.api("owner", "GET", ROUTE + "/branch_protections/main")
    assert status == 200
    expected = ["fixture-reviewer", "fixture-outsider", "fixture-verifier"]
    assert before["required_approvals"] == 3
    assert sorted(before["approvals_whitelist_username"]) == sorted(expected)
    assert "changed=0 " in forge.policy(options)
    # Identity differences remain real drift, even when only a list changes.
    status, _ = forge.api(
        "owner",
        "PATCH",
        ROUTE + "/branch_protections/main",
        {"approvals_whitelist_username": expected[:2]},
    )
    assert status == 200
    forge.policy(options)
    _, restored = forge.api("owner", "GET", ROUTE + "/branch_protections/main")
    assert sorted(restored["approvals_whitelist_username"]) == sorted(expected)
    assert restored["required_approvals"] == 3
    assert restored["protected_file_patterns"] == ".forgejo/**"
    forge.events.append(
        {
            "case": "native-policy-identity-order-and-real-drift",
            "configured_approval_names": expected,
            "first_readback": before,
            "restored_readback": restored,
            "second_apply_changed_zero": True,
        }
    )
