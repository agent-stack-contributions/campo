"""Merged-but-undeployed inventory: grouping, bundled risk, holds, staleness."""

from datetime import UTC, datetime

from control_plane.delivery.undeployed import build_report, render_report

NOW = datetime(2026, 12, 28, 12, tzinfo=UTC)


def target(name="tenant-a", **kw):
    base = {
        "name": name,
        "running_sha": "base1",
        "deployed_shas": ["base1"],
        "provenance": "known",
    }
    base.update(kw)
    return base


def commit(sha, owner, days=3, effects=(), gates=()):
    return {
        "sha": sha,
        "owner": owner,
        "merged_at": "2026-12-25T12:00:00+00:00",
        "effects": list(effects),
        "gates": list(gates),
        "paths": [],
    }


def test_bundled_release_example_from_issue():
    # Tenant fix + shared engine change + second team's feature, one target.
    commits = [
        commit("tenant-fix", "team-tenant", effects=["feature"]),
        commit("engine", "team-platform", effects=["shared"]),
        commit("experiment", "team-other", effects=["feature"], gates=["approval"]),
    ]
    report = build_report([target()], commits, now=NOW)
    assert report["deploy_triggered"] is False
    (t,) = report["targets"]
    assert t["status"] == "pending"
    assert t["forgotten"] is False
    assert {g["owner"] for g in t["groups"]} == {
        "team-tenant",
        "team-platform",
        "team-other",
    }
    assert t["bundled_risk"]["bundled"] is True
    assert t["bundled_risk"]["risk"] == "medium"
    assert t["bundled_risk"]["shared_dependencies"] == ["engine"]
    assert t["groups"][0]["oldest_age_days"] == 3.0
    assert any("approval" in g["unresolved_gates"] for g in t["groups"])
    assert "tenant-fix" in render_report(report)


def test_migration_plus_multi_owner_is_high_risk():
    commits = [commit("a", "one", effects=["migration"]), commit("b", "two")]
    (t,) = build_report([target()], commits, now=NOW)["targets"]
    assert t["bundled_risk"]["risk"] == "high"
    assert t["bundled_risk"]["migration_effects"] == ["a"]


def test_intentional_pin_is_not_forgotten():
    (t,) = build_report(
        [target(intentional_hold=True, hold_reason="pin")],
        [commit("new", "team-tenant")],
        now=NOW,
    )["targets"]
    assert t["status"] == "intentional-hold"
    assert t["forgotten"] is False
    assert t["hold_reason"] == "pin"


def test_unknown_provenance_is_not_assumed_clean():
    (t,) = build_report([target(running_sha="", provenance="unknown")], [], now=NOW)[
        "targets"
    ]
    assert t["status"] == "unknown-provenance"
    assert t["pending"] == []


def test_unknown_owner_is_routed_for_resolution_not_assigned():
    (t,) = build_report([target()], [commit("x", "")], now=NOW)["targets"]
    assert t["unknown_owners"] == ["x"]
    assert t["groups"][0]["needs_resolution"] is True


def test_up_to_date_and_deployed_shas_excluded():
    (t,) = build_report([target()], [commit("base1", "any")], now=NOW)["targets"]
    assert t["status"] == "up-to-date"
    assert t["bundled_risk"]["risk"] == "none"


def test_previous_assessment_invalidated_when_candidate_changes():
    first = build_report([target()], [commit("a", "one")], now=NOW)
    prev = {
        "target": "tenant-a",
        "fingerprint": first["targets"][0]["assessment_fingerprint"],
    }
    same = build_report(
        [target()], [commit("a", "one")], now=NOW, previous_assessment=prev
    )
    assert same["targets"][0]["previous_assessment_valid"] is True
    changed = build_report(
        [target()],
        [commit("a", "one"), commit("b", "one")],
        now=NOW,
        previous_assessment=prev,
    )
    assert changed["targets"][0]["previous_assessment_stale"] is True
    assert changed["targets"][0]["previous_assessment_valid"] is False


def test_same_pending_release_converges_on_one_owner():
    commits = [commit("a", "one"), commit("b", "one"), commit("c", "two")]
    report = build_report([target("t1"), target("t2")], commits, now=NOW)
    (conv,) = report["convergence"]
    assert conv["targets"] == ["t1", "t2"]
    assert conv["canonical_owner"] == "one"  # most pending commits, deterministic
    assert report["targets"][0]["canonical_owner"] == "one"


def test_released_but_not_running_vs_unreleased():
    commits = [commit("a", "one"), commit("b", "one")]
    tgt = target(release_sha="rel1", release_deployed_shas=["rel1", "a"])
    (t,) = build_report([tgt], commits, now=NOW)["targets"]
    assert t["released_not_running"] == ["a"]
    assert t["unreleased_pending"] == ["b"]
    # release sha alone, without ancestry, is unknown -- not guessed
    (t2,) = build_report(
        [{"name": "tenant-a", "running_sha": "base1", "release_sha": "rel1"}],
        commits,
        now=NOW,
    )["targets"]
    assert t2["release_unknown"] is True
    assert t2["released_not_running"] == []
    assert t2["ancestry_unknown"] is True


def test_missing_sha_and_unknown_effect_are_unknown_not_clean():
    (t,) = build_report(
        [target()], [{"owner": "one", "effects": ["migrations"]}], now=NOW
    )["targets"]
    assert t["status"] == "unknown-provenance"
    assert t["malformed_commits"] == 1
    (t2,) = build_report(
        [target()], [commit("x", "one", effects=["migrations"])], now=NOW
    )["targets"]
    assert t2["pending"][0]["unknown_effects"] == ["migrations"]
    assert t2["unknown_effects"] == ["migrations"]
    assert t2["bundled_risk"]["bundled"] is True


def test_ancestry_unknown_when_only_running_sha_given():
    (t,) = build_report(
        [{"name": "tenant-a", "running_sha": "base1"}], [commit("old", "one")], now=NOW
    )["targets"]
    assert t["ancestry_unknown"] is True
    assert t["status"] == "unknown-provenance"
    (t2,) = build_report(
        [target(ancestors=["base1", "old"])], [commit("old", "one")], now=NOW
    )["targets"]
    assert t2["status"] == "up-to-date"


def test_fingerprint_includes_effects_owners_and_release():
    first = build_report([target()], [commit("a", "one", effects=["feature"])], now=NOW)
    prev = {
        "target": "tenant-a",
        "fingerprint": first["targets"][0]["assessment_fingerprint"],
    }
    changed = build_report(
        [target(release_sha="r1")],
        [commit("a", "two", effects=["migration"])],
        now=NOW,
        previous_assessment=prev,
    )
    assert changed["targets"][0]["previous_assessment_stale"] is True


def test_canonical_owner_never_unknown_and_overlap_converges():
    commits = [commit("a", ""), commit("b", ""), commit("c", "two")]
    report = build_report([target("t1"), target("t2")], commits, now=NOW)
    assert report["targets"][0]["canonical_owner"] == "two"
    assert report["targets"][0]["needs_owner_resolution"] is False
    only_unknown = build_report([target()], [commit("a", "")], now=NOW)["targets"][0]
    assert only_unknown["canonical_owner"] is None
    assert only_unknown["needs_owner_resolution"] is True
    overlap = build_report(
        [
            target("t1", deployed_shas=["base1", "b"]),
            target("t2", deployed_shas=["base1"]),
        ],
        [commit("a", "one"), commit("b", "two")],
        now=NOW,
    )
    (conv,) = overlap["convergence"]
    assert conv["pending_shas"] == ["a", "b"]
    assert conv["targets"] == ["t1", "t2"]


def test_forgotten_needs_age_and_no_gates():
    fresh = commit("a", "one")
    fresh["merged_at"] = "2026-12-28T11:00:00+00:00"
    (t,) = build_report([target()], [fresh], now=NOW)["targets"]
    assert t["forgotten"] is False
    (t2,) = build_report([target()], [commit("a", "one")], now=NOW)["targets"]
    assert t2["forgotten"] is True


def test_multi_target_previous_assessment_and_naive_age_is_utc():
    first = build_report([target("t1"), target("t2")], [commit("a", "one")], now=NOW)
    prev = [
        {"target": t["target"], "fingerprint": t["assessment_fingerprint"]}
        for t in first["targets"]
    ]
    same = build_report(
        [target("t1"), target("t2")],
        [commit("a", "one")],
        now=NOW,
        previous_assessment=prev,
    )
    assert all(t["previous_assessment_valid"] for t in same["targets"])
    naive = commit("a", "one")
    naive["merged_at"] = "2026-12-25T12:00:00"
    (t,) = build_report([target()], [naive], now=NOW)["targets"]
    assert t["pending"][0]["age_days"] == 3.0


def test_release_only_unreviewed_commit_is_not_up_to_date():
    # Running artifact sits on the reviewed branch; only the release
    # artifact carries an unreviewed commit.
    (t,) = build_report(
        [
            target(
                running_sha="tip",
                deployed_shas=["tip", "c1"],
                release_extra_shas=["hot"],
            )
        ],
        [commit("c1", "one")],
        now=NOW,
    )["targets"]
    assert t["pending"] == []
    assert t["status"] == "unknown-provenance"
    assert t["unreviewed_release_shas"] == ["hot"]
    assert t["unreviewed_running_shas"] == []
    assert t["bundled_risk"]["risk"] != "none"
    assert t["bundled_risk"]["bundled"] is True


def test_previous_assessment_never_valid_under_unknown_state():
    first = build_report([target()], [commit("a", "one")], now=NOW)
    prev = {
        "target": "tenant-a",
        "fingerprint": first["targets"][0]["assessment_fingerprint"],
    }
    # Same candidate, but the merged-commit set can no longer be read:
    # an empty pending list must not match the old fingerprint as valid.
    (t,) = build_report(
        [target()], [], now=NOW, previous_assessment=prev, commits_unknown=True
    )["targets"]
    assert t["previous_assessment_valid"] is False
    assert t["previous_assessment_stale"] is True
    # Ancestry unknown (running sha without a deployed set).
    (t,) = build_report(
        [target(deployed_shas=None)],
        [commit("a", "one")],
        now=NOW,
        previous_assessment=prev,
    )["targets"]
    assert t["ancestry_unknown"] is True
    assert t["previous_assessment_valid"] is False
    # Extra-commit state unknown.
    (t,) = build_report(
        [target(extra_unknown=True)],
        [commit("a", "one")],
        now=NOW,
        previous_assessment=prev,
    )["targets"]
    assert t["previous_assessment_valid"] is False
    assert t["previous_assessment_stale"] is True


def test_unknown_target_stays_empty_and_does_not_skew_convergence():
    commits = [commit("a", "one"), commit("b", "two")]
    report = build_report(
        [
            target("healthy-a", running_sha="base1", deployed_shas=["base1"]),
            target("healthy-b", running_sha="base2", deployed_shas=["base2"]),
            target(
                "missing-ref", running_sha="", deployed_shas=None, provenance="unknown"
            ),
            target("unknown-ancestry", running_sha="run1", deployed_shas=None),
        ],
        commits,
        now=NOW,
    )
    by_name = {t["target"]: t for t in report["targets"]}
    for unknown_name in ("missing-ref", "unknown-ancestry"):
        unk = by_name[unknown_name]
        assert unk["status"] == "unknown-provenance"
        assert unk["pending"] == []
        assert unk["groups"] == []
        assert unk["release_unknown"] is True
        assert unk["released_not_running"] == []
        assert unk["unreleased_pending"] == []
    assert len(report["convergence"]) == 1
    assert report["convergence"][0]["targets"] == ["healthy-a", "healthy-b"]
    assert report["convergence"][0]["pending_shas"] == ["a", "b"]


def test_previous_assessment_invalid_on_malformed_missing_ref_and_unknown_provenance():
    first = build_report([target()], [commit("a", "one")], now=NOW)
    prev = {
        "target": "tenant-a",
        "fingerprint": first["targets"][0]["assessment_fingerprint"],
    }
    cases = [
        ([target()], [{"owner": "one"}]),
        ([target(running_sha="", deployed_shas=None)], [commit("a", "one")]),
        ([target(provenance="unknown")], [commit("a", "one")]),
    ]
    for tgt, coms in cases:
        (entry,) = build_report(tgt, coms, now=NOW, previous_assessment=prev)["targets"]
        assert entry["previous_assessment_valid"] is False
        assert entry["previous_assessment_stale"] is True


def test_non_known_provenance_values_fail_closed():
    first = build_report([target()], [commit("a", "one")], now=NOW)
    prev = {
        "target": "tenant-a",
        "fingerprint": first["targets"][0]["assessment_fingerprint"],
    }
    for bad_prov in ("unverified", "stale", "", None):
        (entry,) = build_report(
            [target(provenance=bad_prov)],
            [commit("a", "one")],
            now=NOW,
            previous_assessment=prev,
        )["targets"]
        assert entry["status"] == "unknown-provenance"
        assert entry["pending"] == []
        assert entry["release_unknown"] is True
        assert entry["previous_assessment_valid"] is False
        assert entry["previous_assessment_stale"] is True


def test_malformed_commits_reported_once_with_zero_or_multiple_targets():
    commits = [{"owner": "one"}, commit("a", "one")]
    zero = build_report([], commits, now=NOW)
    assert len(zero["unknown_commits"]) == 1
    multi = build_report([target("t1"), target("t2")], commits, now=NOW)
    assert len(multi["unknown_commits"]) == 1
    for entry in multi["targets"]:
        assert entry["malformed_commits"] == 1
