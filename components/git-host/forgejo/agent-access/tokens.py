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

KEY = "CAMPO_FORGEJO_TOKEN"
# Both roles comment on pull requests, so both need write:issue. The team's units
# still cap what each role can do: a reviewer's token can't push code.
# Forgejo rejects non-repository scopes such as `read:user` with HTTP 400 when
# `repositories` is set (only `read:issue`, `write:issue`, `read:repository`, and
# `write:repository` are permitted on repository-scoped tokens). Keep this list
# strictly within those four repository scopes; re-test against real Forgejo before
# adding any scope here.
SCOPES = ["write:repository", "write:issue"]


if TYPE_CHECKING:
    from team_sync import UNITS as UNITS
    from team_sync import _rollback_patched as _rollback_patched
    from team_sync import _verify_all_teams as _verify_all_teams
    from team_sync import check_teams as check_teams
    from team_sync import expected as expected
    from team_sync import sync_teams as sync_teams
    from team_sync import team_map as team_map
else:
    _team_sync = import_module(f"{_prefix}team_sync")
    UNITS = _team_sync.UNITS
    expected = _team_sync.expected
    team_map = _team_sync.team_map
    check_teams = _team_sync.check_teams
    sync_teams = _team_sync.sync_teams
    _verify_all_teams = _team_sync._verify_all_teams
    _rollback_patched = _team_sync._rollback_patched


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


def _pre_apply_teams(
    reconciler: "Reconciler", *, repair_only: bool
) -> list[tuple[str, str, dict[str, Any]]]:
    """Gate team handling before credential issuance.

    Unattended token repair must not change team permissions: a team
    that differs from UNITS (e.g. missing repo.actions) is refused by
    the read-only check, as on main, instead of being PATCHed. Team
    grants change only during an explicit apply.
    """
    if repair_only:
        check_teams(reconciler)
        return []
    return sync_teams(reconciler)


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
    patched = _pre_apply_teams(reconciler, repair_only=repair_only)
    try:
        _enroll_after_sync(reconciler, load, store, repair_only=repair_only)
        if post_sync is not None:
            post_sync()
        # Final validation after all post-sync work: a concurrent excess
        # grant landing during credential issuance or the post_sync write
        # (after sync_teams' own final sweep) must not be silently
        # accepted. Inside this guard, a Refusal rolls back only teams
        # this apply PATCHed; _rollback_patched preserves a concurrent
        # value. A write landing between this check and return is
        # still undetectable without a conditional update (see the
        # accepted gap in sync_teams); the next preflight/check catches it.
        _verify_all_teams(reconciler)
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
