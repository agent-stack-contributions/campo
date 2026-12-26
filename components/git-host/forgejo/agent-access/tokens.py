"""Manage account memberships and rotate repository-scoped credentials."""

import hmac
import re
import secrets
from collections.abc import Callable
from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from policy import Refusal
    from reconcile import Reconciler
else:
    _prefix = f"{__package__}." if __package__ else ""
    Refusal = import_module(f"{_prefix}policy").Refusal

# Approved repository/role constraint (owner decision for CAM-841): the two
# managed teams for the approved repository only, and nothing above this.
# repo.actions is read-only for both roles; the team's other units cap the
# rest. Exceeding UNITS (an extra unit, a higher level, or a malformed
# level) is excess access, not drift to repair: apply refuses instead of
# silently downgrading. Before changing any entry here, re-check the
# approved policy, run the targeted Forgejo-access tests, and re-test
# against real Forgejo (the in-process double cannot prove effective
# repo.actions access).
UNITS = {
    "developer": {"repo.code": "write", "repo.pulls": "write", "repo.actions": "read"},
    "reviewer": {"repo.code": "read", "repo.pulls": "write", "repo.actions": "read"},
}
# Forgejo unit access levels, lowest to highest. Only used to tell a
# team that grants less than UNITS from one that grants more.
_UNIT_LEVELS = {"none": 0, "read": 1, "write": 2, "admin": 3}
KEY = "CAMPO_FORGEJO_TOKEN"
# Both roles comment on pull requests, so both need write:issue. The team's units
# still cap what each role can do: a reviewer's token can't push code.
# Forgejo rejects non-repository scopes such as `read:user` with HTTP 400 when
# `repositories` is set (only `read:issue`, `write:issue`, `read:repository`, and
# `write:repository` are permitted on repository-scoped tokens). Keep this list
# strictly within those four repository scopes; re-test against real Forgejo before
# adding any scope here.
SCOPES = ["write:repository", "write:issue"]


def expected(reconciler: "Reconciler") -> dict[str, str]:
    e = reconciler.e
    return e.grants if e.version == 2 else {e.repository: e.role}


def team_map(reconciler: "Reconciler") -> dict[str, dict[str, int]]:
    e = reconciler.e
    return e.teams if e.version == 2 else {e.repository: {e.role: e.team}}


def _team_state(
    reconciler: "Reconciler", repository: str, role: str, team_id: int
) -> tuple[str, dict[str, Any]]:
    """Fetch a managed team and validate everything except its units.

    The repo list, permission, and flags are never repaired by apply: a
    mismatch means the team is not the approved one for this role.
    """
    path = f"/api/v1/teams/{team_id}"
    _, team = reconciler.forge.call("GET", path)
    repos = list(reconciler.forge.pages(path + "/repos"))
    if (
        team.get("permission") != UNITS[role]["repo.code"]
        or team.get("includes_all_repositories") is not False
        or team.get("can_create_org_repo") is not False
        or len(repos) != 1
        or repos[0]["full_name"] != repository
        or repos[0]["private"] is not True
    ):
        raise Refusal("Forgejo team does not match approved repository and role")
    return path, team


def _units_grant_less(live: Any, desired: dict[str, str]) -> bool:
    """True only when every live unit is listed and no higher than desired.

    A missing unit counts as "none". An unlisted unit, a higher level, or
    an unknown level is more (or unknowable) access, not less.
    """
    if not isinstance(live, dict) or not all(
        isinstance(level, str) and level in _UNIT_LEVELS for level in desired.values()
    ):
        return False
    if any(
        not isinstance(key, str)
        or not isinstance(level, str)
        or key not in desired
        or level not in _UNIT_LEVELS
        for key, level in live.items()
    ):
        return False
    return all(
        _UNIT_LEVELS[live.get(key, "none")] <= _UNIT_LEVELS[level]
        for key, level in desired.items()
    )


def _check_negative_probe(reconciler: "Reconciler") -> None:
    if reconciler.e.version == 2:
        _, probe = reconciler.forge.call(
            "GET", "/api/v1/repos/" + reconciler.e.negative[-1]
        )
        if (
            probe.get("private") is not True
            or probe.get("full_name") != reconciler.e.negative[-1]
        ):
            raise Refusal("Negative probe must be an existing private repository")


def check_teams(reconciler: "Reconciler") -> None:
    """Read-only check: every managed team must already match UNITS exactly."""
    for repository, roles in team_map(reconciler).items():
        for role, team_id in roles.items():
            _, team = _team_state(reconciler, repository, role, team_id)
            if team.get("units_map") != UNITS[role]:
                raise Refusal(
                    "Forgejo team does not match approved repository and role"
                )
    _check_negative_probe(reconciler)


def _rollback_patched(
    reconciler: "Reconciler",
    patched: list[tuple[str, str, dict[str, Any]]],
) -> bool:
    """Best-effort restore of teams already PATCHed by sync_teams().

    Only a team still holding exactly the value apply set is restored, so
    a concurrent change made after our PATCH is never overwritten. A
    restore counts only after a read-back shows the snapshot, not on the
    PATCH's 200 alone. Returns True when every patched team was restored
    (or already held its snapshot); False if any restore could not be
    confirmed.
    """
    complete = True
    for path, role, snapshot in reversed(patched):
        try:
            _, team = reconciler.forge.call("GET", path)
        except Refusal:
            complete = False
            continue
        if team.get("units_map") == UNITS[role]:
            # Re-check immediately before the restore PATCH: a concurrent
            # excess grant landing between the first GET and the PATCH
            # must be preserved, not overwritten by the snapshot. If the
            # re-check sees anything other than UNITS, leave the team
            # alone and report the rollback unconfirmed. Forgejo has no
            # conditional/CAS team update, so the window between this
            # re-check and the PATCH cannot be closed; the read-back
            # below still catches writes landing after the PATCH.
            try:
                _, fresh = reconciler.forge.call("GET", path)
            except Refusal:
                complete = False
                continue
            if fresh.get("units_map") != UNITS[role]:
                complete = False
                continue
            try:
                reconciler.forge.call(
                    "PATCH", path, {"units_map": dict(snapshot)}, ok=(200,)
                )
            except Refusal:
                # Ambiguous restore: it may have committed before the
                # error. Fall through to the read-back below and count
                # it only if the snapshot is actually confirmed.
                pass
            # A 200 alone does not prove the restore landed, and a
            # failed PATCH may still have committed. Read the team
            # back and only count it complete if it now holds the snapshot.
            try:
                _, restored = reconciler.forge.call("GET", path)
            except Refusal:
                complete = False
                continue
            # Report the difference by marking the rollback
            # unconfirmed: the caller turns this False into a Refusal
            # stating the rollback could not be confirmed, instead of
            # reporting a clean refusal while the team still differs
            # from its snapshot.
            if restored.get("units_map") != snapshot:
                complete = False
        elif team.get("units_map") != snapshot:
            # Someone changed the team after apply; leave their value alone.
            complete = False
    return complete


def _plan_repairs(
    reconciler: "Reconciler",
) -> list[tuple[str, str, str, dict[str, Any]]]:
    """Preflight every managed team; return the repairs needed, unmutated."""
    planned: list[tuple[str, str, str, dict[str, Any]]] = []
    for repository, roles in team_map(reconciler).items():
        for role, team_id in roles.items():
            path, team = _team_state(reconciler, repository, role, team_id)
            if team.get("units_map") == UNITS[role]:
                continue
            if not _units_grant_less(team.get("units_map"), UNITS[role]):
                raise Refusal(
                    "Forgejo team does not match approved repository and role"
                )
            planned.append((path, repository, role, dict(team["units_map"])))
    return planned


def _verify_all_teams(reconciler: "Reconciler") -> None:
    """Refuse unless every managed team is exactly at UNITS.

    Run after the apply loop: a team that was exact when its turn came
    and was never PATCHed would otherwise never be seen again, so an
    excess grant landing on it during a later team's PATCH would let
    apply succeed with the excess in place. The concurrent value is
    preserved -- the caller rolls back only teams it actually PATCHed.
    """
    for repository, roles in team_map(reconciler).items():
        for role, team_id in roles.items():
            _, team = _team_state(reconciler, repository, role, team_id)
            if team.get("units_map") != UNITS[role]:
                raise Refusal(
                    "Forgejo team does not match approved repository and role"
                )


def _apply_repairs(reconciler: "Reconciler") -> list[tuple[str, str, dict[str, Any]]]:
    """PATCH each team needing repair, re-validating every team first.

    Every managed team is re-read here -- including teams that were
    already exact at preflight -- so an excess grant landing after
    preflight is refused when its team's turn comes, not silently
    skipped. The current team is recorded in ``patched`` before its
    verification GET, so a failed or mismatched verification rolls it
    back too. A PATCH that returns 200 but is followed by a read-back
    showing anything other than UNITS (a concurrent write landing
    after our PATCH) is likewise a failure: rollback preserves such a
    concurrent value and the caller reports the rollback unconfirmed.

    A final sweep re-reads every managed team after the loop: a team
    that was exact when its turn came and was never PATCHed would
    otherwise never be seen again, so an excess grant landing on it
    during a later team's PATCH would let apply succeed with the
    excess in place. The sweep refuses on any team not exactly at
    UNITS, and the rollback below restores teams already patched.
    """
    patched: list[tuple[str, str, dict[str, Any]]] = []
    try:
        for repository, roles in team_map(reconciler).items():
            for role, team_id in roles.items():
                path, fresh = _team_state(reconciler, repository, role, team_id)
                if fresh.get("units_map") == UNITS[role]:
                    continue
                if not _units_grant_less(fresh.get("units_map"), UNITS[role]):
                    raise Refusal(
                        "Forgejo team does not match approved repository and role"
                    )
                snapshot = dict(fresh["units_map"])
                try:
                    reconciler.forge.call(
                        "PATCH", path, {"units_map": dict(UNITS[role])}, ok=(200,)
                    )
                except Refusal:
                    # Ambiguous failure: Forgejo may have committed the
                    # PATCH before returning 503 or dropping the
                    # connection. Record the team tentatively; the
                    # rollback below re-reads it and restores it only if
                    # it holds UNITS, leaves a concurrent value alone,
                    # and reports unconfirmed if it cannot tell.
                    patched.append((path, role, snapshot))
                    raise
                # Track before verification: a GET failure or mismatch
                # after a successful PATCH must still roll this team back.
                patched.append((path, role, snapshot))
                # Read the team again after the change and report any
                # difference: a 200 PATCH is not proof the intended
                # units_map landed, and a concurrent write after the
                # PATCH shows up here as a mismatch (see the accepted
                # gap in sync_teams()).
                _, team = reconciler.forge.call("GET", path)
                if team.get("units_map") != UNITS[role]:
                    raise Refusal(
                        f"Forgejo team {path} differs after PATCH: "
                        f"expected {UNITS[role]!r}, "
                        f"read back {team.get('units_map')!r}"
                    )
        _verify_all_teams(reconciler)  # final sweep, see helper
    except Refusal:
        if patched and not _rollback_patched(reconciler, patched):
            raise Refusal(
                "Forgejo team sync failed and rollback could not be confirmed; "
                "re-run apply"
            ) from None
        raise
    return patched


def sync_teams(reconciler: "Reconciler") -> list[tuple[str, str, dict[str, Any]]]:
    """Bring the two managed teams in line with UNITS during apply.

    Only teams named in the approved policy are touched, and only their
    units_map, set to exactly UNITS. A team granting less than UNITS
    (for example one still missing repo.actions) is repaired and then
    re-read. A team granting more than UNITS -- an unlisted unit, a
    higher level, or a malformed level -- stops apply with an error
    instead of being quietly downgraded, as check_teams() always has.

    Every managed team and the negative probe are preflighted before
    any PATCH, so a refusal for a later team or for the probe cannot
    leave an earlier team already mutated. Each team is then re-read
    again immediately before its PATCH -- including teams that were
    already exact at preflight -- and read back after its PATCH. That
    re-check refuses an excess grant that landed before the re-read
    and catches one that lands after the PATCH, but it cannot refuse
    a grant that lands between the re-read and the PATCH itself: see
    the accepted gap below. A failed verification rolls the current
    team back too.
    After the loop, a final sweep re-reads every team
    and refuses if any is not exactly at UNITS, so a write landing on
    an already-passed, never-PATCHed team during a later repair is
    caught instead of left in place.

    Concurrency policy (accepted gap, owner decision 2026-12-26 on
    review 748): Forgejo exposes no conditional (CAS/etag) update for
    a team, so a single PATCH is last-writer-wins, and only one apply
    runs at a time. The GET-to-PATCH window is therefore accepted:
    the team is read again after every change and any difference
    from the expected value is reported (as a Refusal naming the
    expected and actual units_map) and rolled back best-effort,
    rather than silently accepted. The re-check and read-back narrow
    the race and detect a concurrent write that lands after our
    PATCH, but a write landing just before our PATCH applies can
    still be overwritten by that PATCH; no sequence of GETs can
    eliminate that window without a conditional update. Such a write
    is lost undetected: it is gone before any later read, so a retry
    or check sees exactly UNITS and reports nothing. This is a
    refusal-and-convergence policy for writes outside that window,
    not atomicity.

    Forgejo has no multi-team transaction, so a mid-apply failure can
    still leave teams patched for a moment. On failure, already-patched
    teams (including the one whose verification failed, and any team
    whose PATCH outcome was ambiguous) are rolled back best-effort to
    their pre-PATCH snapshot, only while they still hold the applied
    value, and each restore is confirmed by read-back; re-running apply
    is idempotent and converges the remaining teams. If rollback cannot
    be confirmed, apply refuses with that stated, rather than reporting
    a clean refusal while a team is left in the applied state.

    Returns the (path, role, snapshot) triples for teams actually
    PATCHed, so a caller whose later step fails can roll those teams
    back the same way instead of leaving a partial apply behind.
    """
    _plan_repairs(reconciler)
    _check_negative_probe(reconciler)
    return _apply_repairs(reconciler)


def managed_tokens(reconciler: "Reconciler") -> list[dict[str, Any]]:
    return [
        t
        for t in reconciler.forge.pages(
            reconciler.tokens, authorization=reconciler.basic
        )
        if t["name"].startswith("campo-")
    ]


def revoke(reconciler: "Reconciler", tokens: list[dict[str, Any]]) -> None:
    for token in tokens:
        token_id = token["id"]
        if type(token_id) is not int or token_id <= 0:
            raise Refusal("Invalid Forgejo token ID")
        reconciler.forge.call(
            "DELETE",
            f"{reconciler.tokens}/{token_id}",
            ok=(204, 404),
            authorization=reconciler.basic,
        )


def usable(reconciler: "Reconciler", value: object) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{40}", value):
        return False

    def probe(repository: str) -> tuple[int, Any]:
        return reconciler.forge.call(
            "GET",
            "/api/v1/repos/" + repository,
            ok=(200, 401, 403, 404),
            authorization="token " + value,
        )

    grants = expected(reconciler)
    for repository, role in grants.items():
        status, row = probe(repository)
        if (
            status != 200
            or row["full_name"] != repository
            or not all(
                row["permissions"].get(key) is expected_value
                for key, expected_value in {
                    "pull": True,
                    "push": role == "developer",
                    "admin": False,
                }.items()
            )
        ):
            return False
    return bool(grants) and all(
        probe(repository)[0] == 404 for repository in reconciler.e.negative
    )


def memberships(reconciler: "Reconciler", *, remove_all: bool = False) -> None:
    grants = {} if remove_all else expected(reconciler)
    for repository, roles in team_map(reconciler).items():
        for role, team_id in roles.items():
            path = f"/api/v1/teams/{team_id}/members/{reconciler.e.login}"
            if grants.get(repository) == role:
                reconciler.forge.call("PUT", path, ok=(204,))
            else:
                reconciler.forge.call("DELETE", path, ok=(204, 404))
                if reconciler.forge.call("GET", path, ok=(200, 404))[0] != 404:
                    raise Refusal("Managed team membership remains")


def retire(reconciler: "Reconciler") -> None:
    if not reconciler.account(create=False):
        return
    try:
        revoke(reconciler, managed_tokens(reconciler))
        if managed_tokens(reconciler):
            raise Refusal("Managed credentials remain after retirement")
    finally:
        memberships(reconciler, remove_all=True)


def check_repair_grant(reconciler: "Reconciler") -> None:
    e = reconciler.e
    if e.version != 2 or not e.grants or not reconciler.account(create=False):
        raise Refusal("Repair requires an existing shared grant and account")
    for repository, roles in team_map(reconciler).items():
        for role, team_id in roles.items():
            path = f"/api/v1/teams/{team_id}/members/{e.login}"
            status, _ = reconciler.forge.call("GET", path, ok=(200, 404))
            if (status == 200) != (e.grants.get(repository) == role):
                raise Refusal(
                    "Forgejo membership changed; apply the approved grant first"
                )


def _pre_sync_gate(reconciler: "Reconciler", *, repair_only: bool) -> bool:
    """Validate/retire before any team mutation; True if enroll must return.

    Repair checks and empty-grants retirement must refuse (or retire)
    without first PATCHing teams. This also covers the direct
    enroll_credential() lead path, which bypasses Reconciler.enroll()'s
    empty-grants guard.
    """
    if repair_only:
        check_repair_grant(reconciler)
        return False
    if not expected(reconciler):
        retire(reconciler)
        return True
    return False


def _enroll_after_sync(
    reconciler: "Reconciler",
    load: Callable[[], str | None],
    store: Callable[[str], None],
    *,
    repair_only: bool,
) -> None:
    e = reconciler.e
    if not repair_only:
        reconciler.account(create=True)
    rows = managed_tokens(reconciler)
    name = e.token_name
    if e.version == 1 and any(t["name"] != name for t in rows):
        raise Refusal(
            "Existing enrollment differs; retire the original grant before changing it"
        )
    if not repair_only:
        memberships(reconciler)
    value = load()
    matching = [
        t
        for t in rows
        if (t["name"] == name or (e.version == 2 and t["name"].startswith(name + "-")))
        and isinstance(value, str)
        and value[-8:] == t.get("token_last_eight")
    ]
    if (
        len(matching) == 1
        and (e.version == 2 or len(rows) == 1)
        and set(matching[0].get("scopes") or []) == set(SCOPES)
        and usable(reconciler, value)
    ):
        revoke(reconciler, [t for t in rows if t["id"] != matching[0]["id"]])
        return
    if e.version == 1:
        revoke(reconciler, rows)
        rows = []
    elif any(t["name"] == name for t in rows):
        # A retry cannot recover the plaintext of an unconfirmed issuance.
        name += "-" + secrets.token_hex(4)
    _, issued = reconciler.forge.call(
        "POST",
        reconciler.tokens,
        {
            "name": name,
            "scopes": SCOPES,
            "repositories": [
                {"owner": owner, "name": repo}
                for owner, repo in (
                    target.split("/") for target in sorted(expected(reconciler))
                )
            ],
        },
        ok=(201,),
        authorization=reconciler.basic,
    )
    if not usable(reconciler, issued["sha1"]):
        revoke(reconciler, [issued])
        raise Refusal("New Forgejo credential failed effective permission check")
    store(issued["sha1"])
    if not hmac.compare_digest(load() or "", issued["sha1"]):
        raise Refusal("Hermes did not retain the issued credential")
    revoke(reconciler, rows)


def enroll(
    reconciler: "Reconciler",
    load: Callable[[], str | None],
    store: Callable[[str], None],
    *,
    repair_only: bool = False,
    post_sync: Callable[[], None] | None = None,
) -> None:
    # post_sync runs inside the same rollback guard as the credential
    # issuance (e.g. the git-config file write): a failure there must
    # restore the patched teams too, rather than leaving a synced team
    # and a stored token with no git-config. A retry re-syncs the
    # teams and reuses the already-stored credential, so the partial
    # state is recoverable by re-running enroll.
    e = reconciler.e
    if _pre_sync_gate(reconciler, repair_only=repair_only):
        return
    if not repair_only:
        # Read-only refusable validation before any team mutation: an
        # existing account must authenticate, and a v1 name conflict
        # must refuse, without first PATCHing teams. (repair_only
        # already ran check_repair_grant() in the gate above.)
        # account(create=False) returns False when the account is
        # missing (its tokens cannot be listed yet) and validates
        # authentication when it exists.
        if reconciler.account(create=False):
            rows = managed_tokens(reconciler)
            if e.version == 1 and any(t["name"] != e.token_name for t in rows):
                raise Refusal(
                    "Existing enrollment differs; retire the original grant before changing it"
                )
    patched = sync_teams(reconciler)
    try:
        _enroll_after_sync(reconciler, load, store, repair_only=repair_only)
        if post_sync is not None:
            post_sync()
    except Refusal:
        # A post-sync failure must not leave a partial apply behind:
        # roll the patched teams back to their snapshots and report it
        # if that cannot be confirmed. Re-running enroll re-syncs and
        # converges; if rollback was unconfirmed a concurrent value may
        # stand, which the next preflight refuses on excess.
        if patched and not _rollback_patched(reconciler, patched):
            raise Refusal(
                "Forgejo team sync succeeded but a later step failed and "
                "rollback could not be confirmed; re-run apply"
            ) from None
        raise
    except Exception as exc:
        # Same partial-apply protection for non-Refusal failures (e.g.
        # the credential store). If rollback cannot be confirmed, that
        # is the failure the caller must act on: report it explicitly
        # (keeping the original error as the cause) instead of masking
        # it behind the original error. When rollback is confirmed,
        # re-raise the original error unchanged.
        if patched and not _rollback_patched(reconciler, patched):
            raise Refusal(
                "Forgejo team sync succeeded but a later step failed and "
                "rollback could not be confirmed; re-run apply"
            ) from exc
        raise
