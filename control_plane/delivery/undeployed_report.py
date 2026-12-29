"""Report helpers for merged-but-undeployed inventory.

Pure helpers shared by ``build_report``: fingerprinting, pending
selection, grouping, owner/risk decisions, release splits and previous
assessment validation. No git, no I/O.
"""

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

EFFECTS = ("shared", "config", "migration", "feature", "other")
RISKY_EFFECTS = ("shared", "config", "migration")
UP_TO_DATE, PENDING = "up-to-date", "pending"
UNKNOWN_PROVENANCE, INTENTIONAL_HOLD = "unknown-provenance", "intentional-hold"
UNKNOWN_OWNER = "unknown"


def _parse(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _age_days(merged_at: Any, now: datetime) -> float | None:
    parsed = _parse(merged_at)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return max(0.0, (now - parsed).total_seconds() / 86400)


def _owner(commit: dict[str, Any]) -> str:
    owner = commit.get("owner") or commit.get("author") or ""
    return str(owner) if str(owner).strip() else UNKNOWN_OWNER


def _effects(commit: dict[str, Any]) -> list[str]:
    return [e for e in (commit.get("effects") or []) if e in EFFECTS]


def _unknown_effects(commit: dict[str, Any]) -> list[str]:
    return sorted({str(e) for e in (commit.get("effects") or []) if e not in EFFECTS})


def _fingerprint(  # noqa: PLR0913 -- fingerprint inputs
    target: str,
    running_ref: str,
    pending: list[dict[str, Any]],
    release_sha: str = "",
    running_extra: list[str] | None = None,
    release_extra: list[str] | None = None,
) -> str:
    payload = {
        "target": target,
        "running_ref": running_ref or "",
        "release_sha": release_sha or "",
        "running_extra": sorted(running_extra or []),
        "release_extra": sorted(release_extra or []),
        "pending": sorted(
            (
                {
                    "sha": c["sha"],
                    "owner": _owner(c),
                    "effects": sorted(_effects(c)),
                    "unknown_effects": _unknown_effects(c),
                    "gates": sorted(c.get("gates") or []),
                }
                for c in pending
                if c.get("sha")
            ),
            key=lambda d: d["sha"],
        ),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _supplied(target: dict[str, Any], *keys: str) -> bool:
    return any(k in target and target[k] is not None for k in keys)


def _pending_for(
    target: dict[str, Any], commits: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """(pending, malformed, ancestry_unknown). Ancestry is only known when
    deployed_shas/ancestors were supplied; with only a running sha, older
    commits inside it would be misreported, so report unknown instead."""
    deployed = {s for s in (target.get("deployed_shas") or []) if s}
    deployed |= {s for s in (target.get("ancestors") or []) if s}
    running = target.get("running_sha") or target.get("running_ref") or ""
    if running:
        deployed.add(str(running))
    ancestry_unknown = bool(running) and not _supplied(
        target, "deployed_shas", "ancestors"
    )
    malformed = [c for c in commits if not c.get("sha")]
    pending = [c for c in commits if c.get("sha") and c["sha"] not in deployed]
    return pending, malformed, ancestry_unknown


def _groups(
    pending: list[dict[str, Any]], target: str, now: datetime
) -> list[dict[str, Any]]:
    by_owner: dict[str, list[dict[str, Any]]] = {}
    for commit in pending:
        by_owner.setdefault(_owner(commit), []).append(commit)
    groups = []
    for owner in sorted(by_owner):
        members = sorted(by_owner[owner], key=lambda c: str(c.get("sha")))
        ages = [
            a
            for a in (_age_days(c.get("merged_at"), now) for c in members)
            if a is not None
        ]
        groups.append(
            {
                "owner": owner,
                "target": target,
                "commits": [c["sha"] for c in members],
                "oldest_age_days": max(ages) if ages else None,
                "unresolved_gates": sorted(
                    {g for c in members for g in (c.get("gates") or [])}
                ),
                "needs_resolution": owner == UNKNOWN_OWNER,
            }
        )
    return groups


def _canonical_owner(pending: list[dict[str, Any]]) -> str | None:
    counts: dict[str, int] = {}
    for c in pending:
        owner = _owner(c)
        if owner != UNKNOWN_OWNER:
            counts[owner] = counts.get(owner, 0) + 1
    if not counts:
        return None
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]


def _bundled_risk(
    pending: list[dict[str, Any]], unreviewed_shas: list[str] | None = None
) -> dict[str, Any]:
    owners = sorted({_owner(c) for c in pending})
    effects = sorted({e for c in pending for e in _effects(c)})
    unknown_effects = sorted({e for c in pending for e in _unknown_effects(c)})
    risky = [e for e in effects if e in RISKY_EFFECTS]
    canonical = _canonical_owner(pending)
    unreviewed = sorted(set(unreviewed_shas or []))
    bundled = (
        len(owners) > 1
        or (bool(risky) and len(pending) > 1)
        or bool(unknown_effects)
        or bool(unreviewed)
    )
    if not pending and not unreviewed:
        level = "none"
    elif any(e == "migration" for e in risky) and len(owners) > 1:
        level = "high"
    elif bundled:
        level = "medium"
    else:
        level = "low"
    return {
        "bundled": bundled,
        "risk": level,
        "owners": owners,
        "effects": effects,
        "unknown_effects": unknown_effects,
        "unreviewed_shas": unreviewed,
        "shared_dependencies": sorted(
            {c["sha"] for c in pending if "shared" in _effects(c)}
        ),
        "configuration_changes": sorted(
            {c["sha"] for c in pending if "config" in _effects(c)}
        ),
        "migration_effects": sorted(
            {c["sha"] for c in pending if "migration" in _effects(c)}
        ),
        "commits_by_other_owners": sorted(
            {
                c["sha"]
                for c in pending
                if _owner(c) != canonical and _owner(c) != UNKNOWN_OWNER
            }
        )
        if canonical
        else [],
        "all_commits": sorted({c["sha"] for c in pending}),
    }


def _previous_map(previous_assessment: Any) -> dict[str, str]:  # noqa: C901, PLR0912 -- one validator for all accepted shapes
    """Normalise one assessment, a list, a {target: fp|{fingerprint}} map, or
    a full report produced by ``build_report`` (``targets`` entries carrying
    ``assessment_fingerprint``). Anything else raises ValueError so callers
    reject unrecognised input instead of silently ignoring it."""
    if previous_assessment is None:
        return {}
    if isinstance(previous_assessment, dict):
        if "targets" in previous_assessment:
            allowed = {
                "targets",
                "deploy_triggered",
                "unknown_commits",
                "convergence",
                "collection_warnings",
            }
            if set(previous_assessment) - allowed:
                raise ValueError("unrecognised previous-assessment report keys")
            if not isinstance(previous_assessment["targets"], list):
                raise ValueError("previous-assessment targets must be a list")
            out: dict[str, str] = {}
            for item in previous_assessment["targets"]:
                if not isinstance(item, dict) or "target" not in item:
                    raise ValueError("previous-assessment target entry needs a target")
                fp = item.get("assessment_fingerprint", item.get("fingerprint"))
                if not isinstance(fp, str) or not fp:
                    raise ValueError(
                        "previous-assessment target entry needs assessment_fingerprint"
                    )
                out[str(item["target"])] = fp
            return out
        if "target" in previous_assessment:
            fp = previous_assessment.get(
                "fingerprint", previous_assessment.get("assessment_fingerprint")
            )
            if not isinstance(fp, str) or not fp:
                raise ValueError("previous-assessment needs a fingerprint")
            return {str(previous_assessment["target"]): fp}
        if not previous_assessment:
            return {}
        out = {}
        for name, value in previous_assessment.items():
            if isinstance(value, str) and value:
                out[str(name)] = value
            elif isinstance(value, dict):
                fp = value.get("fingerprint", value.get("assessment_fingerprint"))
                if not isinstance(fp, str) or not fp:
                    raise ValueError(
                        f"previous-assessment for {name!r} needs a fingerprint"
                    )
                out[str(name)] = fp
            else:
                raise ValueError(f"unrecognised previous-assessment for {name!r}")
        return out
    if isinstance(previous_assessment, (list, tuple)):
        out = {}
        for item in previous_assessment:
            if not isinstance(item, dict) or "target" not in item:
                raise ValueError("previous-assessment list entries need a target")
            fp = item.get("fingerprint", item.get("assessment_fingerprint"))
            if not isinstance(fp, str) or not fp:
                raise ValueError("previous-assessment list entry needs a fingerprint")
            out[str(item["target"])] = fp
        return out
    raise ValueError("unrecognised previous-assessment format")


def _release_split(
    target: dict[str, Any], pending: list[dict[str, Any]], release_sha: str
) -> tuple[list[str], list[str], bool]:
    """(released_not_running, unreleased_pending, release_unknown)."""
    release_supplied = _supplied(target, "release_deployed_shas", "release_ancestors")
    release_ancestors = {s for s in (target.get("release_deployed_shas") or []) if s}
    release_ancestors |= {s for s in (target.get("release_ancestors") or []) if s}
    if release_sha:
        release_ancestors.add(release_sha)
    if release_sha and release_supplied:
        return (
            sorted({c["sha"] for c in pending if c["sha"] in release_ancestors}),
            sorted({c["sha"] for c in pending if c["sha"] not in release_ancestors}),
            False,
        )
    if release_sha:
        return [], [], True
    if release_supplied:
        return (
            sorted({c["sha"] for c in pending if c["sha"] in release_ancestors}),
            sorted({c["sha"] for c in pending if c["sha"] not in release_ancestors}),
            False,
        )
    return [], [], True


def _extra_shas(target: dict[str, Any], *keys: str) -> list[str]:
    out: set[str] = set()
    for key in keys:
        for value in target.get(key) or []:
            if value:
                out.add(str(value))
    return sorted(out)
