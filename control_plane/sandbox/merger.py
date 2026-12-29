"""The `campo-merge` Forgejo account behind `delivery.autonomous_merge`.

One non-admin account on the sandbox Forgejo, write on the admitted repository
only, with a token scoped `write:repository`, `read:issue`, and `read:user`.
`read:issue` covers Forgejo's review timeline check for hidden draft reviews;
it still needs no `write:issue` because pause and revert tasks go through Paperclip.

Everything here is reversible except creating the account:

* `autonomous_merge: true` creates (or reuses) the account, grants it write on the
  repository, issues the token once and adds it to `main`'s merge allowlist.
* `autonomous_merge: false` removes it from the allowlist on the next apply, revokes
  its token, deletes the token file and disables the account. The account stays,
  prohibited from login, so the audit trail keeps its name.

The account never appears in an approvals allowlist, so its reviews cannot count.
"""

import secrets
from pathlib import Path
from typing import Any

from control_plane.sandbox import actions, organization, team
from control_plane.sandbox.services import Api, ApiError

ACCOUNT = organization.MERGER
TOKEN_NAME = "campo-merge"  # noqa: S105 -- a file or token name, not a secret
# `read:issue` is required when `control_plane.clients.forgejo` inspects
# `/issues/<n>/timeline` to account for hidden draft (PENDING) reviews.
# `write:issue` stays omitted because pause and revert tasks use Paperclip.
SCOPES = ["write:repository", "read:issue", "read:user"]
PASSWORD = "merge-password"  # noqa: S105 -- a file or token name, not a secret
TOKEN = "merge.token"  # noqa: S105 -- in `<private>/delivery`, as `organization.merger_login` reads


def enabled(conf: dict[str, Any] | None) -> bool:
    """Whether the operator opted in. Absent means off."""
    return bool(conf and conf.get("enabled", True) and conf.get("autonomous_merge"))


def exists(forge: Api) -> bool:
    try:
        forge.object(f"/api/v1/users/{ACCOUNT}")
    except ApiError as error:
        if error.status == 404:
            return False
        raise
    return True


def _login(forge: Api, password: str) -> Api:
    """The account's own session: only it may issue or delete its tokens."""
    own = Api(forge.origin)
    own.authenticate(ACCOUNT, password)
    return own


def _disable(forge: Api, prohibit: bool, password: str | None = None) -> None:
    body: dict[str, Any] = {
        "login_name": ACCOUNT,
        "source_id": 0,
        "prohibit_login": prohibit,
    }
    if password is not None:
        # Sync Forgejo's password when re-enabling an existing account whose
        # local merge-password file was missing or rotated.
        body["password"] = password
        body["must_change_password"] = False
    forge.call(f"/api/v1/admin/users/{ACCOUNT}", body, method="PATCH")


def _password(directory: Path) -> str:
    path = directory / PASSWORD
    if not path.is_file():
        path.touch(mode=0o600)
        path.write_text(secrets.token_urlsafe(32))
    path.chmod(0o600)
    return path.read_text().strip()


def _can_reuse_token(own: Api, token: str) -> bool:
    # A previous rotation may have succeeded on Forgejo but failed to save locally.
    required = set(SCOPES)
    return any(
        row.get("name") == TOKEN_NAME
        and row.get("token_last_eight") == token[-8:]
        and required.issubset(row.get("scopes") or [])
        for row in own.call(f"/api/v1/users/{ACCOUNT}/tokens") or []
    )


def _revoke(forge: Api, password: str) -> None:
    own = _login(forge, password)
    for row in own.call(f"/api/v1/users/{ACCOUNT}/tokens") or []:
        if str(row.get("name")) == TOKEN_NAME:
            own.call(f"/api/v1/users/{ACCOUNT}/tokens/{row['id']}", method="DELETE")


def enable(directory: Path, forge: Api, repository: str) -> None:
    """Create or reuse the account, grant it write and issue its one token."""
    password = _password(directory)
    if not exists(forge):
        forge.call(
            "/api/v1/admin/users",
            {
                "username": ACCOUNT,
                "login_name": ACCOUNT,
                "email": f"{ACCOUNT}@agents.invalid",
                "password": password,
                "must_change_password": False,
                "send_notify": False,
                "visibility": "private",
            },
        )
    else:
        _disable(forge, False, password=password)
    own = _login(forge, password)
    account = own.object("/api/v1/user")
    if account.get("login") != ACCOUNT or account.get("is_admin") is not False:
        raise RuntimeError(f"{ACCOUNT} is not the expected non-admin account.")
    forge.call(
        f"/api/v1/repos/{team.ORGANIZATION}/{repository}/collaborators/{ACCOUNT}",
        {"permission": "write"},
        method="PUT",
    )
    path = directory / TOKEN
    token = path.read_text().strip() if path.is_file() else ""
    if token and _can_reuse_token(own, token):
        return
    # Forgejo shows a token's plaintext once: reissue rather than reuse a lost
    # or under-scoped one.
    _revoke(forge, password)
    issued = own.call(
        f"/api/v1/users/{ACCOUNT}/tokens", {"name": TOKEN_NAME, "scopes": SCOPES}
    )
    path.touch(mode=0o600)
    path.write_text(str(issued["sha1"]))
    path.chmod(0o600)


def disable(directory: Path, forge: Api | None) -> None:
    """Revoke the token, delete its file and disable the account; keep the account."""
    (directory / TOKEN).unlink(missing_ok=True)
    if forge is None or not exists(forge):
        return
    password_file = directory / PASSWORD
    try:
        # Forgejo token revocation requires campo-merge's own password; when no
        # password file exists, skip revoke and rely on prohibit_login below.
        # Trade-off: any pre-existing tokens stay in Forgejo's token table until
        # rotated, so verify on the target Forgejo version that prohibit_login
        # rejects API token calls before relying on it for lost-password recovery.
        if password_file.is_file():
            _revoke(forge, password_file.read_text().strip())
    finally:
        # Disabling must not wait on a revoke that failed: the account goes dark first.
        _disable(forge, True)


def protect(forge: Api, repository: str, private: Path) -> None:
    """Put `campo-merge` on (or take it off) the merge allowlist of `main`."""
    organization.protect(
        forge,
        repository,
        preserve=actions.opted_in(private, repository),
        merger=organization.merger_login(private),
    )
