"""Check the standing lead's Forgejo credential from inside the sandbox guest."""

import argparse
import getpass
import json
import re
import time
from importlib import import_module
from pathlib import Path
from typing import Any

from control_plane.delivery.board import list_issues
from control_plane.sandbox import install, lead_access, repository_access, team
from control_plane.sandbox.delivery_config import _argument
from control_plane.sandbox.doctor_result import Result
from control_plane.sandbox.settings import atomic_json
from control_plane.systemd import ServiceSpec, TimerSpec, render_service, render_timer

tokens = import_module("components.git-host.forgejo.agent-access.tokens")
STATUS = "access/status.json"
SERVICE = "campo-access-check.service"
TIMER = "campo-access-check.timer"
UNIT_DIR = Path("/etc/systemd/system")
ERRORS = (OSError, RuntimeError, ValueError, TypeError, KeyError)
PROBE_STATUS = (200, 401, 403, 404)


def read_status(private: Path) -> dict[str, Any]:
    try:
        row = json.loads((private / STATUS).read_text())
    except (OSError, ValueError):
        return {}
    return row if isinstance(row, dict) else {}


def save_status(private: Path, row: dict[str, Any]) -> None:
    path = private / STATUS
    path.parent.mkdir(mode=0o700, exist_ok=True)
    atomic_json(path, row)


def probe(reconciler: Any, token: str | None) -> str:
    """Only a consistent 401 on a stored credential is eligible for repair."""
    if not reconciler.e.grants:
        return "no-grant" if not token else "wrong-grant"
    if not token:
        return "missing"
    if not re.fullmatch(r"[a-f0-9]{40}", token):
        return "wrong-grant"

    def get(path: str) -> tuple[int, Any]:
        code, row = reconciler.forge.call(
            "GET", "/api/v1/" + path, ok=PROBE_STATUS, authorization="token " + token
        )
        return code, row

    who, account = get("user")
    granted = [
        (repo, role, *get("repos/" + repo))
        for repo, role in reconciler.e.grants.items()
    ]
    if who == 401 and all(code == 401 for _, _, code, _ in granted):
        return "stale"
    # Forgejo refuses /user for repository-scoped PATs: read:user cannot be added.
    # Accept that specific 403 only if every repository and denial probe matches.
    if who not in (200, 403) or (
        who == 200 and account.get("login") != reconciler.e.login
    ):
        return "wrong-grant"
    for repo, role, code, row in granted:
        if (
            code != 200
            or row.get("full_name") != repo
            or not all(
                (row.get("permissions") or {}).get(key) is expected
                for key, expected in {
                    "pull": True,
                    "push": role == "developer",
                    "admin": False,
                }.items()
            )
        ):
            return "wrong-grant"
    return (
        "ok"
        if all(get("repos/" + repo)[0] == 404 for repo in reconciler.e.negative)
        else "wrong-grant"
    )


def token_metadata(
    reconciler: Any, token: str, previous: dict[str, Any]
) -> dict[str, Any]:
    suffix = token[-8:]
    matching = [
        item
        for item in reconciler.managed_tokens()
        if item.get("token_last_eight") == suffix
        and (
            item["name"] == reconciler.e.token_name
            or item["name"].startswith(reconciler.e.token_name + "-")
        )
    ]
    if len(matching) != 1:
        return {}
    created = matching[0].get("created_at")
    if not isinstance(created, str) or not re.fullmatch(
        r"[0-9TZ:+.\-]{10,40}", created
    ):
        # Some Forgejo releases omit creation time on listed tokens. Never use
        # the check time as a substitute for an unknown issuance time.
        created = (
            previous.get("token_created_at")
            if previous.get("token_last_eight") == suffix
            else None
        )
    return {"token_last_eight": suffix, "token_created_at": created}


def alert_owner(directory: Path, enrollment: Any) -> None:
    managed = json.loads((directory / team.POLICY).read_text())
    api = team.paperclip_owner(directory, managed)
    owner = api.object("/api/auth/get-session")["user"]["id"]
    title = "Restore the standing lead's Forgejo access"
    marker = f"<!-- campo-access-check:{enrollment.agent} -->"
    issues = list_issues(
        api.call, enrollment.company, {"projectId": enrollment.project, "q": title}
    )
    if any(
        marker in (row.get("description") or "")
        and row.get("status") not in ("done", "cancelled")
        for row in issues
    ):
        return
    created = api.call(
        f"/api/companies/{enrollment.company}/issues",
        {
            "title": title,
            "description": f"{marker}\nThe guest could not restore the lead's Forgejo credential after three repair attempts. Check Forgejo and the saved grant, then run `./campo sandbox apply`.",
            "projectId": enrollment.project,
            "assigneeUserId": owner,
            "status": "todo",
            "priority": "high",
        },
    )
    issue = api.object(f"/api/issues/{created['id']}")
    if (
        marker not in issue.get("description", "")
        or issue.get("assigneeUserId") != owner
    ):
        raise RuntimeError(
            "The access repair issue was not assigned to the sandbox owner."
        )


def tick(private: Path, port: int, now: int) -> None:
    directory = private / "team"
    repository = team.admitted_repository(directory)
    if not repository or not enabled(directory):
        return
    old = read_status(private)
    row = {**old, "checked_at": now, "enabled": True}
    try:
        enrollment = lead_access.grant(directory, repository, saved_only=True)
        if old.get("agent") != enrollment.agent:
            old = {}
            row = {"checked_at": now, "enabled": True, "agent": enrollment.agent}
        reconciler = lead_access.reconciler_for(
            directory, f"http://127.0.0.1:{port}", enrollment
        )
        token = lead_access.profile_token()
        row["state"] = probe(reconciler, token)
    except ERRORS:
        row["state"] = "check-failed"
        save_status(private, row)
        return

    # A rewritten profile can lose the token entirely. Use the same cooldown
    # as for a revoked token so neither failure can trigger writes on every tick.
    if (
        row["state"] in ("stale", "missing")
        and now - old.get("last_attempt", -3600) >= 3600
    ):
        token = repair(private, reconciler, row, now)
    store_health(private, reconciler, token, row)
    # Require three consecutive failed repairs before opening an owner issue so
    # brief Forgejo or container restarts do not create false alarms while
    # sustained failures still surface within a few hourly windows.
    if row.get("failures", 0) >= 3 and not row.get("alerted"):
        try:
            alert_owner(directory, enrollment)
        except ERRORS:
            # Keep the counter and retry notification on the next check.
            return
        row["alerted"] = True
        save_status(private, row)


def repair(private: Path, reconciler: Any, row: dict[str, Any], now: int) -> str | None:
    # Persist the rate limit before the first write, including across a crash.
    row["last_attempt"] = now
    save_status(private, row)
    try:
        tokens.enroll(
            reconciler,
            lead_access.profile_token,
            lead_access.profile_env,
            repair_only=True,
        )
        token = lead_access.profile_token()
        if token and probe(reconciler, token) == "ok":
            row.update(state="ok", token_last_eight=token[-8:], token_created_at=now)
            return token
    except ERRORS:
        pass
    row.update(state="repair-failed", failures=row.get("failures", 0) + 1)
    return None


def store_health(
    private: Path, reconciler: Any, token: str | None, row: dict[str, Any]
) -> None:
    if row["state"] == "ok" and token:
        try:
            metadata = token_metadata(reconciler, token, row)
            if not metadata:
                row["state"] = "wrong-grant"
            row.update(metadata)
        except ERRORS:
            row["state"] = "check-failed"
    # A missing token during cooldown does not clear a failed repair.
    if row["state"] in ("ok", "no-grant", "wrong-grant"):
        row.update(failures=0, alerted=False)
    save_status(private, row)


def record_enrollment(private: Path, agent: str, suffix: str, now: int) -> None:
    old = read_status(private)
    if old.get("agent") != agent:
        old = {}
    save_status(
        private,
        {
            **old,
            "agent": agent,
            "state": "pending",
            "token_last_eight": suffix,
            "token_created_at": now,
        },
    )


def doctor_result(private: Path, lead: str | None, now: int) -> Result:
    row = read_status(private)
    state = row.get("state") if row.get("agent") == lead else None
    age = (
        now - row.get("checked_at", 0)
        if isinstance(row.get("checked_at"), int)
        else now
    )
    if row.get("enabled") is False:
        detail, fix = (
            "automatic repair disabled",
            "Enable git_host.access.self_heal and apply for fresh checks.",
        )
    # Allow two 15-minute timer intervals (1800 s) before treating the saved
    # status as stale so one tick skipped by a concurrent apply lock does not
    # fail doctor, while a stopped timer surfaces within 30 minutes.
    elif not state or state == "pending" or not 0 <= age < 1800:
        detail, fix = (
            "no recent access check",
            "Check campo-access-check.timer in the guest.",
        )
    elif state == "wrong-grant":
        detail, fix = "wrong grant", "Run ./campo sandbox apply."
    elif state in ("ok", "no-grant"):
        return Result(
            "forgejo",
            "standing lead credential",
            True,
            "ok" if state == "ok" else "no grant configured",
        )
    elif state in ("stale", "repair-failed"):
        detail, fix = (
            "stale (repairing)",
            "Check the guest access timer or run ./campo sandbox apply.",
        )
    else:
        detail, fix = (
            "credential missing or check failed",
            "Check the guest access timer and run ./campo sandbox apply.",
        )
    return Result("forgejo", "standing lead credential", False, detail, fix)


def enabled(directory: Path) -> bool:
    policy = repository_access.read(directory)
    return (
        policy.get("version") == 2
        and (policy.get("access") or {}).get("self_heal", True) is True
    )


def units(private: Path, port: int) -> dict[str, str]:
    # Run every 15 minutes to catch revoked credentials promptly without adding
    # steady-state load on Forgejo. Keep doctor_result's 1800 s staleness window
    # at least 2x this interval if you change OnUnitActiveSec.
    source = _argument(str(install.ROOT), "Campo source")
    directory = _argument(str(private), "Campo private directory")
    # Pass CAMPO_GUEST_HOME explicitly so versioned releases under
    # `<home>/releases/<rev>/source` resolve `install.STATE` to `<home>/state`
    # instead of `<home>/releases/<rev>/state`.
    guest_home = _argument(str(private.parent), "Campo guest home")
    # Match capacity.py: Lima names the guest home `/home/campo.guest`, while
    # the Linux account itself is the current user (`campo`), not `campo.guest`.
    user = _argument(getpass.getuser(), "Campo guest user")
    return {
        SERVICE: render_service(
            ServiceSpec(
                description="Check the standing lead's Forgejo credential",
                after=("network-online.target", "docker.service"),
                user=user,
                environment=(("CAMPO_GUEST_HOME", guest_home),),
                working_directory=source,
                exec_start=(
                    f"/usr/bin/python3 -m control_plane.sandbox.access_check {directory} {port}"
                ),
                umask="0077",
                no_new_privileges="true",
            )
        ),
        TIMER: render_timer(
            TimerSpec(
                description="Check Forgejo access every 15 minutes",
                on_active_sec="1s",
                on_unit_active_sec="15min",
                accuracy_sec="1s",
                unit=SERVICE,
            )
        ),
    }


def apply(private: Path, port: int, directory: Path = UNIT_DIR) -> None:
    """Install or remove the guest units without transferring secrets to delivery."""
    team_dir = private / "team"
    if not enabled(team_dir) or not team.admitted_repository(team_dir):
        present = [
            directory / name
            for name in (TIMER, SERVICE)
            if (directory / name).is_file()
        ]
        if present:
            install.run("sudo", "systemctl", "stop", TIMER, SERVICE)
            if (directory / TIMER).is_file():
                install.run("sudo", "systemctl", "disable", TIMER)
            install.run("sudo", "rm", "-f", *(str(path) for path in present))
            install.run("sudo", "systemctl", "daemon-reload")
        if team.admitted_repository(team_dir):
            save_status(private, {**read_status(private), "enabled": False})
        return
    changed = False
    for name, content in units(private, port).items():
        path = directory / name
        if not path.is_file() or path.read_text() != content:
            install.run("sudo", "tee", str(path), data=content, capture=True)
            changed = True
    if changed:
        install.run("sudo", "systemctl", "daemon-reload")
    install.run("sudo", "systemctl", "enable", "--now", TIMER)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("private", type=Path)
    parser.add_argument("port", type=int)
    args = parser.parse_args()
    install.require_guest()
    try:
        with team.deployment_lock(args.private, blocking=False):
            tick(args.private, args.port, int(time.time()))
    except BlockingIOError:
        # Apply is already reconciling; do not fight it for the same credential.
        return


if __name__ == "__main__":
    main()
