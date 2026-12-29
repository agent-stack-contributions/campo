"""Report builder for merged-but-undeployed inventory.

``build_report`` groups merged commits per target, labels bundled
risk, holds and unknown provenance, and ``render_report`` prints it.
Pure: inputs are plain dicts, no git or I/O.
"""

from datetime import UTC, datetime
from typing import Any

from control_plane.delivery.undeployed_report import (
    INTENTIONAL_HOLD,
    PENDING,
    UNKNOWN_OWNER,
    UNKNOWN_PROVENANCE,
    UP_TO_DATE,
    _age_days,
    _bundled_risk,
    _canonical_owner,
    _effects,
    _extra_shas,
    _fingerprint,
    _groups,
    _owner,
    _pending_for,
    _previous_map,
    _release_split,
    _unknown_effects,
)


def _classify_target(  # noqa: PLR0913 -- groups target status and provenance flags
    target: dict[str, Any],
    pending: list[dict[str, Any]],
    *,
    release_sha: str,
    held: bool,
    deployed_unknown: bool,
    provenance_gap: bool,
    has_unreviewed: bool,
) -> tuple[str, list[dict[str, Any]], list[str], list[str], bool, bool]:
    if deployed_unknown:
        # Never fabricate pending commits or skew convergence when the
        # target running state itself cannot be proven.
        pending = []
        released_not_running: list[str] = []
        unreleased: list[str] = []
        release_unknown = True
    else:
        released_not_running, unreleased, release_unknown = _release_split(
            target, pending, release_sha
        )
    provenance_unknown = deployed_unknown or provenance_gap
    if provenance_unknown or has_unreviewed:
        status = UNKNOWN_PROVENANCE
    elif held:
        status = INTENTIONAL_HOLD
    elif pending:
        status = PENDING
    else:
        status = UP_TO_DATE
    return (
        status,
        pending,
        released_not_running,
        unreleased,
        release_unknown,
        provenance_unknown,
    )


def build_report(  # noqa: C901, PLR0913 -- one entry per target, helpers above
    targets: list[dict[str, Any]],
    commits: list[dict[str, Any]],
    now: datetime | None = None,
    previous_assessment: Any = None,
    # One day separates work merged only just now, still waiting
    # on normal rollout, from work left undeployed for a while.
    # It applies only to pending work with no unresolved gates
    # and the oldest pending commit at least this old. Lowering
    # it flags hours-old merges as forgotten; raising it lets
    # stale work look merely pending for longer. Before changing
    # it, re-run test_forgotten_needs_age_and_no_gates plus the
    # gated and intentional-hold cases.
    forgotten_after_days: float = 1.0,
    commits_unknown: bool = False,
) -> dict[str, Any]:
    """Group merged-but-undeployed commits by owner and target.

    targets: name, running_sha/running_ref, deployed_shas or ancestors,
    provenance, intentional_hold/hold_reason, release_sha/release_ref and
    release_deployed_shas/release_ancestors. commits: sha, owner,
    merged_at, effects, gates. previous_assessment: one assessment, a list,
    or a mapping by target; stale when target, running ref, release sha,
    pending shas, owners, effects or gates change. forgotten needs pending
    work at least forgotten_after_days old with no unresolved gates.
    """
    now = now or datetime.now(UTC)
    previous = _previous_map(previous_assessment)
    out_targets: list[dict[str, Any]] = []
    malformed_all = [c for c in commits if not c.get("sha")]
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    sha_to_target: dict[str, str] = {}
    for target in targets:
        name = str(target.get("name") or "")
        running_ref = str(target.get("running_sha") or target.get("running_ref") or "")
        release_sha = str(target.get("release_sha") or target.get("release_ref") or "")
        pending, malformed, ancestry_unknown = _pending_for(target, commits)
        running_extra = _extra_shas(
            target, "running_extra_shas", "unreviewed_running_shas", "unreviewed_shas"
        )
        release_extra = _extra_shas(
            target, "release_extra_shas", "unreviewed_release_shas"
        )
        extra_unknown = bool(
            target.get("extra_unknown")
            or target.get("running_extra_unknown")
            or target.get("release_extra_unknown")
        )
        provenance = (
            target["provenance"]
            if "provenance" in target
            else ("known" if running_ref else "unknown")
        )
        held = bool(target.get("intentional_hold"))
        (
            status,
            pending,
            released_not_running,
            unreleased,
            release_unknown,
            provenance_unknown,
        ) = _classify_target(
            target,
            pending,
            release_sha=release_sha,
            held=held,
            deployed_unknown=(
                commits_unknown
                or not running_ref
                or provenance != "known"
                or ancestry_unknown
            ),
            provenance_gap=bool(malformed) or extra_unknown,
            has_unreviewed=bool(running_extra or release_extra),
        )
        gates = {g for c in pending for g in (c.get("gates") or [])}
        ages = [
            a
            for a in (_age_days(c.get("merged_at"), now) for c in pending)
            if a is not None
        ]
        forgotten = (
            status == PENDING
            and not gates
            and bool(ages)
            and max(ages) >= forgotten_after_days
        )
        fingerprint = _fingerprint(
            name, running_ref, pending, release_sha, running_extra, release_extra
        )
        prev_fp = previous.get(name)
        entry = {
            "target": name,
            "running_ref": running_ref,
            "release_sha": release_sha,
            "provenance": provenance,
            "commits_unknown": commits_unknown,
            "ancestry_unknown": ancestry_unknown,
            "extra_unknown": extra_unknown,
            "unreviewed_running_shas": running_extra,
            "unreviewed_release_shas": release_extra,
            "release_unknown": release_unknown,
            "released_not_running": released_not_running,
            "unreleased_pending": unreleased,
            "status": status,
            "intentional_hold": held,
            "hold_reason": target.get("hold_reason") if held else None,
            "forgotten": forgotten,
            "malformed_commits": len(malformed),
            "pending": [
                {
                    "sha": c["sha"],
                    "owner": _owner(c),
                    "merged_at": c.get("merged_at"),
                    "age_days": _age_days(c.get("merged_at"), now),
                    "effects": _effects(c),
                    "unknown_effects": _unknown_effects(c),
                    "gates": sorted(c.get("gates") or []),
                    "paths": list(c.get("paths") or []),
                }
                for c in sorted(pending, key=lambda c: c["sha"])
            ],
            "groups": _groups(pending, name, now),
            "bundled_risk": _bundled_risk(pending, [*running_extra, *release_extra]),
            "canonical_owner": _canonical_owner(pending),
            "needs_owner_resolution": bool(pending)
            and _canonical_owner(pending) is None,
            "unknown_owners": sorted(
                {c["sha"] for c in pending if _owner(c) == UNKNOWN_OWNER}
            ),
            "unknown_effects": sorted(
                {e for c in pending for e in _unknown_effects(c)}
            ),
            "assessment_fingerprint": fingerprint,
            "previous_assessment_valid": prev_fp is not None
            and prev_fp == fingerprint
            and not provenance_unknown,
            "previous_assessment_stale": prev_fp is not None
            and (provenance_unknown or prev_fp != fingerprint),
            "deploy_triggered": False,
        }
        out_targets.append(entry)
        for c in pending:
            other = sha_to_target.setdefault(c["sha"], name)
            if other != name:
                union(other, name)
    components: dict[str, list[dict[str, Any]]] = {}
    for entry in out_targets:
        if entry["pending"]:
            components.setdefault(find(entry["target"]), []).append(entry)
    convergence: list[dict[str, Any]] = []
    for members in components.values():
        if len(members) < 2:
            continue
        shas = sorted({c["sha"] for m in members for c in m["pending"]})
        shared = [c for c in commits if c.get("sha") in set(shas)]
        convergence.append(
            {
                "pending_shas": shas,
                "targets": sorted(m["target"] for m in members),
                "owners": sorted({_owner(c) for m in members for c in m["pending"]}),
                "canonical_owner": _canonical_owner(shared),
                "needs_owner_resolution": _canonical_owner(shared) is None,
            }
        )
    convergence.sort(key=lambda item: str(item["targets"]))
    return {
        "deploy_triggered": False,
        "unknown_commits": malformed_all,
        "targets": out_targets,
        "convergence": convergence,
    }


def render_report(report: dict[str, Any]) -> str:  # noqa: C901, PLR0912 -- one line per surfaced state
    lines = ["Undeployed work (inventory only; no deployment is triggered)"]
    for target in report.get("targets", []):
        lines.append(
            f"- {target['target']}: {target['status']}"
            + (f" ({target['hold_reason']})" if target.get("hold_reason") else "")
            + f" running={target['running_ref'] or 'unknown'}"
            + (f" release={target['release_sha']}" if target.get("release_sha") else "")
        )
        for group in target.get("groups", []):
            age = group["oldest_age_days"]
            lines.append(
                f"    {group['owner']}: {len(group['commits'])} pending "
                f"({', '.join(group['commits'])})"
                + (f", oldest {age:.1f}d" if age is not None else "")
                + (
                    f", gates: {', '.join(group['unresolved_gates'])}"
                    if group["unresolved_gates"]
                    else ""
                )
                + (" (needs owner resolution)" if group["needs_resolution"] else "")
            )
        risk = target.get("bundled_risk", {})
        if risk.get("bundled"):
            lines.append(
                f"    bundled risk ({risk['risk']}): owners={', '.join(risk['owners'])}"
                f" effects={', '.join(risk['effects'])}"
                + (
                    f" unknown-effects={', '.join(risk['unknown_effects'])}"
                    if risk.get("unknown_effects")
                    else ""
                )
                + (
                    f" migrations={', '.join(risk['migration_effects'])}"
                    if risk["migration_effects"]
                    else ""
                )
            )
        if target.get("released_not_running"):
            lines.append(
                f"    released but not running: {', '.join(target['released_not_running'])}"
            )
        if target.get("unreleased_pending"):
            lines.append(
                f"    merged but unreleased: {', '.join(target['unreleased_pending'])}"
            )
        if target.get("commits_unknown"):
            lines.append("    merged commits: unknown (git log could not be read)")
        if target.get("ancestry_unknown"):
            lines.append("    ancestry: unknown")
        if target.get("release_unknown"):
            lines.append("    release state: unknown")
        if target.get("unreviewed_running_shas"):
            lines.append(
                "    running artifact contains commits not on the reviewed branch: "
                + ", ".join(target["unreviewed_running_shas"])
            )
        if target.get("unreviewed_release_shas"):
            lines.append(
                "    release artifact contains commits not on the reviewed branch: "
                + ", ".join(target["unreviewed_release_shas"])
            )
        if target.get("previous_assessment_stale"):
            lines.append("    previous impact assessment is stale: candidate changed")
        if target.get("needs_owner_resolution"):
            lines.append("    no known owner for pending work: route for resolution")
    for item in report.get("convergence", []):
        lines.append(
            f"- overlapping pending release on {', '.join(item['targets'])}"
            f" -> one owner: {item['canonical_owner'] or 'unresolved'}"
        )
    if report.get("unknown_commits"):
        lines.append(
            f"unknown: {len(report['unknown_commits'])} commit(s) without a sha"
        )
    return "\n".join(lines)
