"""Check each role's Forgejo access in both directions.

This is the one definition of "has access". Doctor and setup call `check_roles`;
they must not reimplement it. By default, every probe is non-mutating. The own-PR
approval probe is opt-in (`--probe-own-approval` / `probe_own_approval=True`) because
it POSTs an APPROVED review that Forgejo refuses when self-approval denial is enforced,
but would record if that control were missing.

Allowed: read the repository, push branches (developer only) and comment on pull
requests and issues (needs the `write:issue` scope).
Refused: push to the default branch, merge into it, and approve the role's own PR.
"""

import argparse
import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from control_plane.clients.forgejo import ForgejoClient

BRANCH = "main"
# Higher than any real comment ID. Forgejo checks the token scope before it looks up
# the comment, so 403 means the scope is missing and 404 means the scope is present.
# The probe edits nothing.
ABSENT_COMMENT = 2**31 - 1
ROLES = ("developer", "reviewer")
# Roles that may push non-default branches. A reviewer only reads code.
PUSHERS = frozenset({"developer"})
HTTP_OK, HTTP_FORBIDDEN, HTTP_NOT_FOUND = 200, 403, 404
HTTP_UNPROCESSABLE = 422
HTTP_ERROR = 400


@dataclass(frozen=True)
class Finding:
    """One failed expectation. `capability` names what the role can or can't do."""

    role: str
    capability: str
    detail: str

    def __str__(self) -> str:
        return f"FAIL role={self.role} capability={self.capability}: {self.detail}"


Call = Callable[[str, str, dict[str, Any] | None], tuple[int, Any]]


def client(origin: str, token: str) -> Call:
    """Return a function that calls Forgejo as one role and never follows redirects.

    It returns (status, body). An error status has no body.
    """
    forgejo = ForgejoClient(origin, token, timeout=8)

    def call(method: str, path: str, body: dict[str, Any] | None) -> tuple[int, Any]:
        response = forgejo.request(method, path, body)
        return response.status, response.data if response.status < HTTP_ERROR else None

    return call


def check_role(
    call: Call,
    role: str,
    repository: str,
    login: str | None = None,
    *,
    probe_own_approval: bool = False,
) -> list[Finding]:
    """Test one role's token in both directions and return what failed.

    The own-PR approval probe sends `GET /user` (which needs the read:user scope) and
    `POST .../reviews`. It is off unless asked for, so a read-only caller such as
    doctor never makes either request."""
    if role not in ROLES:
        return [Finding(role, "role", f"unknown role; expected one of {ROLES}")]
    repo = f"/repos/{repository}"
    status, row = call("GET", repo, None)
    if status != HTTP_OK or not isinstance(row, dict):
        return [Finding(role, "read", f"repository request returned HTTP {status}")]
    found: list[Finding] = []
    permissions = row.get("permissions") or {}
    if permissions.get("pull") is not True:
        found.append(Finding(role, "read", "the token can't read the repository"))
    if permissions.get("push") is not (role in PUSHERS):
        found.append(
            Finding(
                role,
                "push-branch" if role in PUSHERS else "push-refused",
                f"expected push={role in PUSHERS}, got {permissions.get('push')}",
            )
        )
    if permissions.get("admin") is not False:
        found.append(Finding(role, "admin-refused", "the token has admin rights"))
    found += _default_branch(call, role, repo)
    found += _comment_scope(call, role, repo)
    if probe_own_approval:
        found += _own_approval(call, role, repo, login)
    return found


def _default_branch(call: Call, role: str, repo: str) -> list[Finding]:
    status, branch = call("GET", f"{repo}/branches/{quote(BRANCH)}", None)
    if status != HTTP_OK or not isinstance(branch, dict):
        return [Finding(role, "branch-protection", f"{BRANCH} returned HTTP {status}")]
    found = []
    for field, capability in (
        ("user_can_push", "push-main-refused"),
        ("user_can_merge", "merge-refused"),
    ):
        if branch.get(field) is not False:
            detail = f"{BRANCH} reports {field}={branch.get(field)}"
            found.append(Finding(role, capability, detail))
    return found


def _comment_scope(call: Call, role: str, repo: str) -> list[Finding]:
    status, _ = call(
        "PATCH", f"{repo}/issues/comments/{ABSENT_COMMENT}", {"body": "access check"}
    )
    if status == HTTP_NOT_FOUND:
        return []
    return [
        Finding(
            role,
            "comment",
            f"the write:issue probe returned HTTP {status}; expected 404 from a "
            "token with the scope",
        )
    ]


def _own_approval(call: Call, role: str, repo: str, login: str | None) -> list[Finding]:
    """Ask Forgejo to approve a PR the role opened. It must refuse (HTTP 422)."""
    if not login:
        return []
    # Forgejo refuses only self-approval. A token that belongs to another account would
    # create a real APPROVED review on this role's PR, so confirm whose token it is
    # before probing.
    status, user = call("GET", "/user", None)
    actual = user.get("login") if isinstance(user, dict) else None
    if status != HTTP_OK or not actual:
        return [
            Finding(role, "credential", f"the token's owner is unknown (HTTP {status})")
        ]
    if actual != login:
        return [
            Finding(role, "credential", f"token belongs to {actual}, expected {login}")
        ]
    status, pulls = call("GET", f"{repo}/pulls?state=open&limit=50", None)
    if status != HTTP_OK or not isinstance(pulls, list):
        return []
    own = [
        p["number"]
        for p in pulls
        if isinstance(p, dict) and (p.get("user") or {}).get("login") == login
    ]
    if not own:
        return []
    status, _ = call(
        "POST", f"{repo}/pulls/{own[0]}/reviews", {"event": "APPROVED", "body": ""}
    )
    if status in (HTTP_UNPROCESSABLE, HTTP_FORBIDDEN):
        return []
    return [
        Finding(
            role,
            "approve-own-pr-refused",
            f"approving the role's own PR #{own[0]} returned HTTP {status}",
        )
    ]


def check_roles(
    origin: str,
    repository: str,
    roles: dict[str, tuple[str | None, str | None]],
    connect: Callable[[str, str], Call] = client,
    *,
    probe_own_approval: bool = False,
) -> list[Finding]:
    """Check every role. `roles` maps a role to its (token, login). A missing token
    fails that role instead of being skipped."""
    found: list[Finding] = []
    for role, (token, login) in roles.items():
        if not token:
            found.append(Finding(role, "credential", "no token is available"))
            continue
        found += check_role(
            connect(origin, token),
            role,
            repository,
            login,
            probe_own_approval=probe_own_approval,
        )
    return found


def read_token(path: Path) -> str | None:
    """Read a private token file. A missing or empty file means no credential."""
    try:
        with path.open() as handle:
            if os.fstat(handle.fileno()).st_mode & 0o077:
                raise PermissionError(f"{path} must not be accessible to others")
            return handle.read().strip() or None
    except FileNotFoundError:
        return None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--repository", required=True, help="OWNER/NAME")
    parser.add_argument(
        "--role",
        action="append",
        required=True,
        metavar="ROLE=TOKEN_FILE[:LOGIN]",
        help="a role, its token file, and optionally its Forgejo login for the "
        "own-PR approval check",
    )
    parser.add_argument(
        "--probe-own-approval",
        action="store_true",
        help="actively POST an APPROVED review on each role's own open PR to verify "
        "Forgejo refuses self-approval (opt-in; off by default so automated checks "
        "cannot mutate a repository that lacks the self-approval control)",
    )
    args = parser.parse_args(argv)
    roles: dict[str, tuple[str | None, str | None]] = {}
    for spec in args.role:
        role, _, rest = spec.partition("=")
        path, _, login = rest.partition(":")
        roles[role] = (read_token(Path(path)) if path else None, login or None)
    found = check_roles(
        args.origin,
        args.repository,
        roles,
        probe_own_approval=args.probe_own_approval,
    )
    for item in found:
        print(item)
    if not found:
        print("ok: " + ", ".join(roles))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
