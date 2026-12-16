#!/usr/bin/env python3
"""Trusted Campo enrollment primitive; never run from an agent profile."""

import argparse
import base64
import fcntl
import hmac
import json
import os
import sys
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, replace
from importlib import import_module
from pathlib import Path
from stat import S_ISDIR
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID

if TYPE_CHECKING:
    import tokens
    from policy import Enrollment, Refusal, is_v2, repository_role, uuid
    from tokens import KEY
    from tokens import SCOPES as SCOPES
else:
    _prefix = f"{__package__}." if __package__ else ""
    _policy = import_module(f"{_prefix}policy")
    tokens = import_module(f"{_prefix}tokens")
    Enrollment = _policy.Enrollment
    Refusal = _policy.Refusal
    is_v2 = _policy.is_v2
    repository_role = _policy.repository_role
    uuid = _policy.uuid
    KEY = tokens.KEY
    SCOPES = tokens.SCOPES


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(  # noqa: PLR0913 -- urllib override
        self, req: Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        return None


class Api:
    def __init__(self, origin: str, header: str, credential: str):
        url = urlsplit(origin)
        if (
            not url.hostname
            or url.username is not None
            or url.path not in ("", "/")
            or url.query
            or url.fragment
            or url.scheme not in ("https", "http")
            or (
                url.scheme == "http"
                and url.hostname not in ("127.0.0.1", "::1", "localhost")
            )
        ):
            raise Refusal("Expected HTTPS origin or disposable loopback HTTP")
        self.origin = origin.rstrip("/")
        self.header = header
        self.credential = credential
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def call(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        ok: tuple[int, ...] = (200,),
        authorization: str | None = None,
    ) -> tuple[int, Any]:
        request = Request(  # noqa: S310 -- constructor validates the origin scheme
            self.origin + path,
            method=method,
            headers={
                self.header: authorization or self.credential,
                "Content-Type": "application/json",
            },
            data=None if body is None else json.dumps(body).encode(),
        )
        try:
            with self.opener.open(request, timeout=8) as response:
                if response.status not in ok:
                    raise Refusal(
                        f"{method} returned unexpected HTTP {response.status}"
                    )
                return int(response.status), json.load(
                    response
                ) if response.status != 204 else None
        except HTTPError as error:
            error.close()
            if error.code in ok:
                return error.code, None
            raise Refusal(f"{method} request failed (HTTP {error.code})") from None
        except (OSError, ValueError):
            raise Refusal(f"{method} request could not be completed") from None

    def pages(
        self, path: str, *, authorization: str | None = None
    ) -> Iterator[dict[str, Any]]:
        # Read to an empty page even if the server caps requested page sizes.
        for page in range(1, 101):
            _, rows = self.call(
                "GET", f"{path}?limit=30&page={page}", authorization=authorization
            )
            if not isinstance(rows, list):
                raise Refusal("Expected a paginated collection")
            if not rows:
                return
            yield from rows
        raise Refusal("Pagination did not terminate")


class Reconciler:
    def __init__(
        self,
        forge: Api,
        hermes: Api | None,
        enrollment: Enrollment,
        seed: bytes,
        git_origin: str | None = None,
    ):
        if len(seed) < 32:
            raise Refusal("Setup seed must contain at least 32 bytes")
        self.forge, self.hermes, self.e = forge, hermes, enrollment
        # Agents may reach Forgejo by another name than the operator does.
        self.git_origin = (git_origin or forge.origin).rstrip("/")
        self.password = hmac.digest(seed, enrollment.marker.encode(), "sha256").hex()
        self.basic = (
            "Basic "
            + base64.b64encode(f"{self.e.login}:{self.password}".encode()).decode()
        )
        self.tokens = f"/api/v1/users/{self.e.login}/tokens"
        self.env = {"profile": self.e.profile, "key": KEY}

    @property
    def git_config(self) -> str:
        """Git config text that makes `git clone` and `git fetch` sign in on first use.

        The helper reads the token from the environment, so the token never reaches a
        URL, a command line or a Git config file. The text holds no secret. Hermes
        refuses to save `GIT_CONFIG_*` variables, so it is delivered as a file.
        """
        helper = (
            f"!f() {{ test $1 = get && echo username={self.e.login} "
            f"&& echo password=${KEY}; }}; f"
        )
        return f'[credential "{self.git_origin}"]\n\thelper = "{helper}"\n'

    @property
    def git_config_path(self) -> str:
        return f"/opt/data/profiles/{self.e.profile}/home/.gitconfig"

    def dashboard(self) -> Api:
        if self.hermes is None:
            raise Refusal("Hermes Dashboard is unavailable")
        return self.hermes

    def profile(self, required: bool) -> bool:
        _, listing = self.dashboard().call("GET", "/api/profiles")
        matching = [p for p in listing["profiles"] if p["name"] == self.e.profile]
        if not matching and not required:
            return False
        if len(matching) != 1 or matching[0]["description"] != self.e.marker:
            raise Refusal("Hermes profile is missing or has an ownership conflict")
        return True

    def account(self, create: bool) -> bool:
        path = f"/api/v1/users/{self.e.login}"
        status, _ = self.forge.call("GET", path, ok=(200, 404))
        if status == 404:
            if not create:
                return False
            self.forge.call(
                "POST",
                "/api/v1/admin/users",
                {
                    "username": self.e.login,
                    "login_name": self.e.login,
                    "email": f"{self.e.login}@agents.invalid",
                    "password": self.password,
                    "must_change_password": False,
                    "send_notify": False,
                    "visibility": "private",
                },
                ok=(201,),
            )
        _, account = self.forge.call("GET", "/api/v1/user", authorization=self.basic)
        if account["login"] != self.e.login or account.get("is_admin") is not False:
            raise Refusal("Forgejo account is not the expected non-admin identity")
        return True

    def check_team(self) -> None:
        tokens.check_teams(self)

    def managed_tokens(self) -> list[dict[str, Any]]:
        return tokens.managed_tokens(self)

    def usable(self, value: object) -> bool:
        return tokens.usable(self, value)

    def enroll(self) -> None:
        self.profile(required=True)
        hermes = self.dashboard()

        def loaded() -> str | None:
            status, response = hermes.call(
                "POST", "/api/env/reveal", self.env, ok=(200, 404)
            )
            return response["value"] if status == 200 else None

        def store(value: str) -> None:
            hermes.call("PUT", "/api/env", {**self.env, "value": value})

        if self.e.version == 2 and not self.e.grants:
            self.retire()
            return
        self.enroll_credential(loaded, store)
        hermes.call(
            "POST",
            "/api/fs/write-text?profile=" + self.e.profile,
            {"path": self.git_config_path, "content": self.git_config},
        )

    def enroll_credential(
        self, load: Callable[[], str | None], store: Callable[[str], None]
    ) -> None:
        tokens.enroll(self, load, store)

    def retire_forgejo(self) -> None:
        tokens.retire(self)

    def clear_profile(self, *, required: bool) -> None:
        if self.profile(required=required):
            hermes = self.dashboard()
            hermes.call(
                "POST",
                "/api/fs/write-text?profile=" + self.e.profile,
                {"path": self.git_config_path, "content": ""},
            )
            hermes.call("DELETE", "/api/env", self.env, ok=(200, 404))
            status, _ = hermes.call("POST", "/api/env/reveal", self.env, ok=(200, 404))
            if status != 404:
                raise Refusal("Forgejo credential remains in the profile")

    def retire(self) -> None:
        self.retire_forgejo()
        self.clear_profile(required=True)


def read_secret(path: str) -> bytes:
    with Path(path).open("rb") as handle:
        if os.fstat(handle.fileno()).st_mode & 0o077:
            raise Refusal("Setup secret file must not be accessible to group or others")
        value = handle.read().strip()
        if not value:
            raise Refusal("Setup secret file is empty")
        return value


@dataclass(frozen=True)
class Grant:
    enrollment: Enrollment
    forge: str
    dashboard: str
    dashboard_key_file: str
    operator_key_file: str
    seed_file: str
    slot: str
    git_origin: str = ""

    @classmethod
    def restore(cls, row: dict[str, Any]) -> "Grant":
        return cls(**{**row, "enrollment": Enrollment(**row["enrollment"])})

    def reconciler(self) -> Reconciler:
        forge = Api(
            self.forge,
            "Authorization",
            "token " + read_secret(self.operator_key_file).decode(),
        )
        try:
            hermes = Api(
                self.dashboard,
                "X-Hermes-Session-Token",
                read_secret(self.dashboard_key_file).decode(),
            )
        except (OSError, ValueError, Refusal):
            hermes = None
        return Reconciler(
            forge,
            hermes,
            self.enrollment,
            read_secret(self.seed_file),
            self.git_origin or None,
        )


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
