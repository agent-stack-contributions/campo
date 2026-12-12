"""Enroll the A1 Runner VM and the execution verifier for one repository.

This runs in the sandbox guest, which already holds Forgejo's owner credential.
The host sends a request on stdin and receives JSON on stdout:

- ``enroll`` rotates the ``campo-verifier`` token into the ``VERIFIER_TOKEN``
  repository Actions secret, deletes the repository's old runner registrations
  and returns two fresh ones (one per Campo label) for the Runner VM's seed.
- ``status`` returns the repository's runners without any credential.
- ``withdraw`` deletes the registrations, the secret and the verifier's tokens.
- ``dispatch`` asks Forgejo to run the default-branch workflow once on the
  head of ``main``, so a freshly imported repository gets a check status with
  no push. The workflow file and the branch are constants in this module.

The verifier password and token exist only in this process and in Forgejo's
secret store. They never reach the host, a worker profile or Paperclip.
"""

import json
import re
import secrets
import sys
from typing import Any

from control_plane.sandbox import actions, forge
from control_plane.sandbox.handoff import name
from control_plane.sandbox.services import Api, ApiError

VERIFIER = "campo-verifier"
# Marks the account as Campo's, so enrollment never adopts a person or an agent.
VERIFIER_NAME = "Campo execution verifier"
VERIFIER_EMAIL = "campo-verifier@verifier.invalid"
# O4: the qualified minimum. A wider scope must first pass
# tests/forgejo/test_agent_access.py and test_permissions.py.
SECRETS = (
    ("VERIFIER_TOKEN", ["write:repository"]),
    ("READ_TOKEN", ["read:repository"]),
)
TOKEN_NAME = "campo-verifier-actions"  # noqa: S105 -- a label
# Identities the verifier must never be: the merger/admin and Campo's own seats.
RESERVED = frozenset({"owner", "admin", "root", "campo", "campo-team"})
READY = frozenset({"idle", "active"})
# The default-branch workflow the dispatch runs, and the branch it runs on.
# Constants, so a candidate can never choose the workflow or the ref.
WORKFLOW = "check.yml"
DEFAULT_BRANCH = "main"


def repository(api: Api, alias: str, operation: str) -> forge.Repository:
    """Return the imported, opted-in repository this Runner serves."""
    repo = forge.admission(api, alias, operation, importing=False)
    if not repo.actions:
        raise RuntimeError(
            f"{alias} is not opted in to Forgejo Actions; add it to actions.repositories."
        )
    repo.require_owned()
    return repo


def require_verifier_account(api: Api, repo: forge.Repository) -> None:
    """Create the verifier account, or check that an existing one is Campo's."""
    if VERIFIER in RESERVED or VERIFIER == repo.owner:
        raise RuntimeError("The verifier must be a separate Forgejo account.")
    try:
        account = api.object(f"/api/v1/users/{VERIFIER}")
    except ApiError as error:
        if error.status != 404:
            raise
        api.call(
            "/api/v1/admin/users",
            {
                "username": VERIFIER,
                "email": VERIFIER_EMAIL,
                "full_name": VERIFIER_NAME,
                "password": secrets.token_urlsafe(32),
                "must_change_password": False,
                "send_notify": False,
                "restricted": True,
                "visibility": "private",
            },
            method="POST",
        )
        account = api.object(f"/api/v1/users/{VERIFIER}")
    if account.get("full_name") != VERIFIER_NAME or account.get("is_admin"):
        raise RuntimeError(
            f"Forgejo account {VERIFIER} exists but is not Campo's execution "
            "verifier; refusing to adopt it."
        )
    require_distinct(api, repo)


def require_distinct(api: Api, repo: forge.Repository) -> None:
    """The verifier posts commit statuses but must never be an admin or owner."""
    route = f"{repo.route}/collaborators/{VERIFIER}/permission"
    try:
        permission = api.object(route).get("permission")
    except ApiError as error:
        if error.status != 404:
            raise
        permission = "none"
    if permission not in ("none", "read", "write"):
        raise RuntimeError(
            f"{VERIFIER} has {permission} access to {repo.alias}; an admin, "
            "merger or operator can't also be the execution verifier."
        )


def rotate_verifier_tokens(api: Api, repo: forge.Repository) -> dict[str, str]:
    """Issue fresh repository-scoped tokens and revoke every older one."""
    # Forgejo requires write collaborator permission to POST /statuses/{sha};
    # branch protection still denies pushes to main and restricts merges to owner.
    api.call(
        f"{repo.route}/collaborators/{VERIFIER}", {"permission": "write"}, method="PUT"
    )
    account = verifier_session(api)
    route = f"/api/v1/users/{VERIFIER}/tokens"
    old = account.call(route) or []
    tokens: dict[str, str] = {}
    for secret_name, scopes in SECRETS:
        issued = account.call(
            route,
            {
                "name": f"{TOKEN_NAME}-{secret_name.lower()}-{secrets.token_hex(4)}",
                "scopes": scopes,
                "repositories": [{"owner": repo.owner, "name": repo.alias}],
            },
            method="POST",
        )
        token = str(issued["sha1"])
        if not token:
            raise RuntimeError(f"Forgejo returned no {secret_name} token.")
        tokens[secret_name] = token
    for token_row in old:
        account.call(f"{route}/{token_row['id']}", method="DELETE")
    return tokens


def verifier_session(api: Api) -> Api:
    """Reset the verifier to a random, unrecorded password and sign in with it."""
    password = secrets.token_urlsafe(32)
    api.call(
        f"/api/v1/admin/users/{VERIFIER}",
        {
            "login_name": VERIFIER,
            "source_id": 0,
            "password": password,
            "must_change_password": False,
            "admin": False,
        },
        method="PATCH",
    )
    account = Api(api.origin)
    account.authenticate(VERIFIER, password)
    return account


def store_secrets(api: Api, repo: forge.Repository, tokens: dict[str, str]) -> None:
    for secret_name, token in tokens.items():
        api.call(
            f"{repo.route}/actions/secrets/{secret_name}",
            {"data": token},
            method="PUT",
        )


def register(api: Api, repo: forge.Repository, instance: str) -> list[dict[str, Any]]:
    """Replace the repository's runner registrations with one per Campo label."""
    repo.delete_runners()
    registrations = []
    for label in actions.LABELS:
        registered = api.call(
            f"{repo.route}/actions/runners",
            {"name": f"{label}-{instance}", "description": "Campo A1 Runner VM"},
            method="POST",
        )
        registrations.append(
            {
                "label": label,
                "id": int(registered["id"]),
                "uuid": str(registered["uuid"]),
                "token": str(registered["token"]),
            }
        )
    return registrations


def runner_rows(repo: forge.Repository) -> list[dict[str, Any]]:
    rows = []
    for runner in repo.runners():
        labels = sorted(
            {
                (
                    label if isinstance(label, str) else str(label.get("name", label))
                ).split(":", 1)[0]
                for label in runner.get("labels") or []
            }
        )
        rows.append(
            {
                "id": runner.get("id"),
                "name": runner.get("name"),
                "status": str(runner.get("status", "")).lower(),
                "labels": labels,
                "version": runner.get("version"),
            }
        )
    return rows


def ready(rows: list[dict[str, Any]], instance: str) -> bool:
    """Exactly this VM's two runners are online, each with only its own label."""
    expected = {f"{label}-{instance}": [label] for label in actions.LABELS}
    return len(rows) == len(expected) and all(
        expected.get(row["name"]) == row["labels"] and row["status"] in READY
        for row in rows
    )


def withdraw(api: Api, repo: forge.Repository) -> None:
    repo.delete_runners()
    for secret_name, _ in SECRETS:
        try:
            api.call(f"{repo.route}/actions/secrets/{secret_name}", method="DELETE")
        except ApiError as error:
            if error.status != 404:
                raise
    try:
        api.object(f"/api/v1/users/{VERIFIER}")
    except ApiError as error:
        if error.status == 404:
            return
        raise
    account = verifier_session(api)
    route = f"/api/v1/users/{VERIFIER}/tokens"
    for token in account.call(route) or []:
        account.call(f"{route}/{token['id']}", method="DELETE")


def dispatch(api: Api, repo: forge.Repository) -> dict[str, Any]:
    """Ask Forgejo to run the default-branch workflow once on the head of main.

    A freshly imported repository has no check status on ``main``, so the merge
    timer waits out its whole window before the first merge. One dispatch closes
    that window without a push, and the lead can use it again to re-run the
    check after a runner outage.
    """
    api.call(
        f"{repo.route}/actions/workflows/{WORKFLOW}/dispatches",
        {"ref": DEFAULT_BRANCH},
        method="POST",
    )
    return {"dispatched": True, "branch": DEFAULT_BRANCH}


def handle(api: Api, request: dict[str, Any]) -> dict[str, Any]:
    action = request["action"]
    repo = repository(api, request["alias"], request["operation"])
    instance = str(request.get("instance", ""))
    if action == "enroll":
        # Opt-in lives in the sandbox config; ensure Forgejo has Actions on before storing secrets.
        api.call(repo.route, {"has_actions": True}, method="PATCH")
        require_verifier_account(api, repo)
        store_secrets(api, repo, rotate_verifier_tokens(api, repo))
        return {"runners": register(api, repo, instance)}
    if action == "status":
        rows = runner_rows(repo)
        return {"runners": rows, "ready": ready(rows, instance)}
    if action == "unregister":
        repo.delete_runners()
        return {"runners": []}
    if action == "withdraw":
        withdraw(api, repo)
        return {"runners": []}
    if action == "dispatch":
        return dispatch(api, repo)
    raise ValueError(f"Unknown Runner enrollment action {action}.")


def main() -> None:
    request = json.load(sys.stdin)
    if not isinstance(request, dict) or set(request) - {
        "action",
        "alias",
        "operation",
        "instance",
        "port",
    }:
        raise ValueError("Invalid Runner enrollment request.")
    name(request["alias"])
    if not re.fullmatch(r"[a-f0-9]{8}", str(request.get("instance", ""))):
        raise ValueError("Invalid Runner VM instance.")
    api = forge.local_forge(int(request["port"]))
    print(json.dumps(handle(api, request)))


if __name__ == "__main__":
    main()
