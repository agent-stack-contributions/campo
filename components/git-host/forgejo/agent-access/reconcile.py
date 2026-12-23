#!/usr/bin/env python3
"""Trusted Campo enrollment primitive; never run from an agent profile."""

import argparse
import fcntl
import json
import os
import socket
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from importlib import import_module
from pathlib import Path
from stat import S_ISDIR
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from uuid import UUID

if TYPE_CHECKING:
    from policy import Enrollment, Refusal, is_v2, repository_role, uuid
    from reconcile_client import (
        Api as Api,
    )
    from reconcile_client import (
        Grant as Grant,
    )
    from reconcile_client import (
        NoRedirect as NoRedirect,
    )
    from reconcile_client import (
        Reconciler as Reconciler,
    )
    from reconcile_client import (
        read_secret as read_secret,
    )
    from tokens import KEY as KEY
    from tokens import SCOPES as SCOPES
else:
    _prefix = f"{__package__}." if __package__ else ""
    _policy = import_module(f"{_prefix}policy")
    _client = import_module(f"{_prefix}reconcile_client")
    tokens = import_module(f"{_prefix}tokens")
    Enrollment = _policy.Enrollment
    Refusal = _policy.Refusal
    is_v2 = _policy.is_v2
    repository_role = _policy.repository_role
    uuid = _policy.uuid
    Api = _client.Api
    Grant = _client.Grant
    NoRedirect = _client.NoRedirect
    Reconciler = _client.Reconciler
    read_secret = _client.read_secret
    KEY = tokens.KEY
    SCOPES = tokens.SCOPES


@dataclass(frozen=True)
class Event:
    company: str
    agent: str
    operation: str
    version: int
    phase: str
    binding: dict[str, Any] | None

    @classmethod
    def parse(cls, row: dict[str, Any]) -> "Event":
        version, phase = row["version"], row["phase"]
        if (
            type(version) is not int
            or not 0 <= version <= 2**53 - 1
            or not isinstance(phase, str)
        ):
            raise Refusal("Invalid lifecycle phase or version")
        return cls(
            uuid(row["companyId"]),
            uuid(row["agentId"]),
            uuid(row["operationId"]),
            version,
            phase,
            row.get("binding"),
        )

    def response(self, status: str) -> dict[str, str | int]:
        return {
            "operationId": self.operation,
            "version": self.version,
            "status": status,
        }


def save(path: Path, row: dict[str, Any]) -> None:
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
        try:
            json.dump(row, handle)
            handle.flush()
            os.fsync(handle.fileno())
            tmp.replace(path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            tmp.unlink(missing_ok=True)


def managed_slots(
    managed: dict[str, Any], registry: str | None = None
) -> list[dict[str, Any]]:
    slots = managed.get("slots")
    if slots is None:
        slots = [
            {
                "port": managed["ports"][0],
                "adminUrl": managed["adminUrl"],
                "adminTokenFile": managed["adminTokenFile"],
            }
        ]
    if registry:
        slots = slots + json.loads(Path(registry).read_text())
    return slots


def choose_grant(policy: dict[str, Any], event: Event) -> Grant:
    binding = event.binding
    if binding is None:
        raise Refusal("Paperclip did not supply a managed gateway binding")
    managed = json.loads(Path(policy["hermesPolicyFile"]).read_text())
    if managed["companyId"] != event.company:
        raise Refusal("The managed profile belongs to another company policy")
    project = uuid(managed["projectId"])
    if is_v2(policy):
        enrollment = Enrollment.for_agent(
            policy, event.company, project, event.agent, binding
        )
    else:
        approved = policy["companies"][event.company][project]
        role = repository_role(approved, binding["role"])
        enrollment = Enrollment.approved(
            policy, event.company, project, event.agent, role
        )
    gateway = urlsplit(binding["gateway"])
    expected = urlsplit(managed["gatewayHost"])
    if (
        gateway.scheme != expected.scheme
        or gateway.hostname != expected.hostname
        or gateway.path != "/p/" + enrollment.profile
        or gateway.username is not None
        or gateway.query
        or gateway.fragment
        or binding["profile"] != enrollment.profile
    ):
        raise Refusal("Paperclip did not reserve the expected named gateway")
    slots = managed_slots(managed, policy.get("hermesRuntimeRegistryFile"))
    matching = [item for item in slots if item["port"] == gateway.port]
    if len(matching) != 1:
        raise Refusal("The named gateway does not match an admitted slot")
    slot = matching[0]
    if slot["adminUrl"].rstrip("/") != binding["dashboard"]:
        raise Refusal("The Dashboard does not match the reserved slot")
    return Grant(
        enrollment,
        policy["forgejoOrigin"],
        slot["adminUrl"],
        slot["adminTokenFile"],
        policy["operatorTokenFile"],
        policy["setupSeedFile"],
        str(slot["port"]),
        policy.get("gitOrigin", ""),
    )


def reconcile_event(policy: dict[str, Any], event: Event, path: Path) -> str:
    row = json.loads(path.read_text()) if path.exists() else {}
    version = row.get("version", -1)
    same_request = (event.operation, event.phase) == (
        row.get("operation"),
        row.get("phase"),
    )
    if event.version < version or (event.version == version and not same_request):
        return "pending"
    if same_request and event.version == version and row["complete"]:
        return "complete"
    if event.phase == "preparing" and row.get("phase") == "terminating":
        return "pending"
    saved = Grant.restore(row["grant"]) if row.get("grant") else None
    if event.phase == "terminating" and saved is None:
        return "complete"
    return apply_event(policy, event, path, saved)


def refresh_lease_timeout() -> float:
    # Default 300.0s matches Waits.capacity (PAPERCLIP_HERMES_CAPACITY_TIMEOUT_MS
    # exported by control_plane/sandbox/team.py). Floor 30.0s stays above
    # apply_event()'s 25s ceiling so a low misconfiguration does not abort cold
    # Dashboard starts mid-upgrade; ceiling 1800.0s bounds a single-slot wait so
    # a wedged capacity socket cannot hang `campo sandbox apply` indefinitely.
    # Diverging from Waits.capacity either times out cold Dashboard starts on
    # --refresh or outlasts the outer refresh budget in repository_access.py.
    # Retest a multi-slot cold --refresh under --install-timeout 3600 and
    # tests/test_forgejo_agent_access.py before changing these bounds.
    raw = os.environ.get("PAPERCLIP_HERMES_CAPACITY_TIMEOUT_MS", "").strip()
    try:
        ms = int(raw)
    except ValueError:
        return 300.0
    if ms <= 0:
        return 300.0
    return min(1800.0, max(30.0, ms / 1000.0))


@contextmanager
def dashboard_lease(grant: Grant, *, timeout: float = 25) -> Iterator[None]:
    # The plugin subprocess has a clean environment. Use the same private mount
    # as the runtime registry, never a socket path from a lifecycle payload.
    path = Path("/etc/paperclip/hermes-capacity.sock")
    if not path.exists():
        yield
        return
    port = urlsplit(grant.dashboard).port
    with socket.socket(socket.AF_UNIX) as connection:
        # lifecycle.mjs gives the whole reconciliation 25 seconds. A slower
        # cold start leaves enrollment pending. Test a cold hire and its retry
        # before changing either timeout.
        connection.settimeout(timeout)
        try:
            connection.connect(str(path))
        except (ConnectionRefusedError, FileNotFoundError):
            # A stopped capacity service can leave its socket behind.
            print(
                "Dashboard not confirmed ready; trying direct access", file=sys.stderr
            )
            yield
            return
        connection.sendall(f"admin {port}\n".encode())
        with connection.makefile("rb") as reply:
            # Older capacity services return unavailable and run every Dashboard.
            if reply.readline(24) != b"ready\n":
                print(
                    "Dashboard not confirmed ready; trying direct access",
                    file=sys.stderr,
                )
            yield


def apply_event(
    policy: dict[str, Any], event: Event, path: Path, saved: Grant | None
) -> str:
    grant = saved
    if event.phase == "preparing":
        if event.company not in policy["companies"] and grant is None:
            return "complete"
        proposed = choose_grant(policy, event)
        if grant is not None and (
            grant.dashboard != proposed.dashboard
            or grant.slot != proposed.slot
            or (not is_v2(policy) and grant != proposed)
        ):
            raise Refusal("Approved binding changed during enrollment")
        grant = proposed
    row = {
        "version": event.version,
        "operation": event.operation,
        "phase": event.phase,
        "grant": asdict(grant) if grant else None,
        "complete": False,
    }
    save(path, row)
    if grant is not None:
        with dashboard_lease(grant):
            reconciler = grant.reconciler()
            if event.phase == "terminating":
                reconciler.retire()
            else:
                reconciler.enroll()
    save(path, {**row, "complete": True})
    return "complete"


def state_directory(policy: dict[str, Any]) -> Path:
    directory = Path(policy["stateDirectory"])
    info = directory.stat(follow_symlinks=False)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077 or not S_ISDIR(info.st_mode):
        raise Refusal(
            "State directory must be private and owned by the lifecycle account"
        )
    return directory


def lifecycle(policy: dict[str, Any], event: Event) -> str:
    if event.phase not in ("preparing", "terminating"):
        return "complete"
    directory = state_directory(policy)
    path = directory / f"{event.company}.{event.agent}"
    with (directory / f"{path.name}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return reconcile_event(policy, event, path)


def refresh(policy: dict[str, Any]) -> None:
    if not is_v2(policy) or not policy["companies"]:
        return
    managed = json.loads(Path(policy["hermesPolicyFile"]).read_text())
    company, project = map(uuid, (managed["companyId"], managed["projectId"]))
    directory = state_directory(policy)
    for agent in policy["agents"][company]:
        path = directory / f"{company}.{uuid(agent)}"
        with path.with_suffix(path.suffix + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not path.is_file():
                continue  # The standing lead and not-yet-prepared slots have no saved grant.
            row = json.loads(path.read_text())
            if row["phase"] != "preparing" or not row.get("grant"):
                continue
            grant = Grant.restore(row["grant"])
            grant = replace(
                grant, enrollment=Enrollment.for_agent(policy, company, project, agent)
            )
            save(path, {**row, "grant": asdict(grant)})
            with dashboard_lease(grant, timeout=refresh_lease_timeout()):
                grant.reconciler().enroll()


def check_setup(path: Path, company: str, paperclip_role: str) -> str | None:
    """Check the project before a hire can reserve a slot or create an account."""
    try:
        policy = json.loads(path.read_text())
        state_directory(policy)
        managed = json.loads(Path(policy["hermesPolicyFile"]).read_text())
        if uuid(managed["companyId"]) != uuid(company):
            return "The Forgejo access policy must match the managed Hermes company."
        project = uuid(managed["projectId"])
        if not policy["companies"]:
            return None
        agent = str(UUID(int=0))
        if is_v2(policy):
            enrollment = Enrollment.for_agent(policy, company, project, agent)
        else:
            role = repository_role(
                policy["companies"][company][project], paperclip_role
            )
            enrollment = Enrollment.approved(policy, company, project, agent, role)
        operator = read_secret(policy["operatorTokenFile"]).decode()
        seed = read_secret(policy["setupSeedFile"])
        forge = Api(policy["forgejoOrigin"], "Authorization", "token " + operator)
        _, owner = forge.call("GET", "/api/v1/user")
        if owner.get("is_admin") is not True:
            return (
                "The Forgejo setup credential must belong to an instance administrator."
            )
        Reconciler(forge, None, enrollment, seed).check_team()
    except Refusal as error:
        return str(error)
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return "Check the Forgejo project policy, private credential files and state directory."
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", required=True, type=Path)
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--check", nargs=2, metavar=("COMPANY", "ROLE"))
    args = parser.parse_args()
    if args.refresh:
        refresh(json.loads(args.policy.read_text()))
        return 0
    if args.check:
        print(json.dumps({"error": check_setup(args.policy, *args.check)}))
        return 0
    return lifecycle_main(args.policy)


def lifecycle_main(path: Path) -> int:
    try:
        event = Event.parse(json.loads(sys.stdin.buffer.read(16384)))
    except (KeyError, TypeError, ValueError, Refusal, AttributeError):
        return 1
    try:
        status = lifecycle(json.loads(path.read_text()), event)
    except (
        Refusal,
        OSError,
        KeyError,
        TypeError,
        ValueError,
    ):
        status = "pending"
    print(json.dumps(event.response(status)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
