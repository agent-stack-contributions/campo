#!/usr/bin/env python3
"""Trusted Campo enrollment primitive; never run from an agent profile."""

import argparse
import base64
import fcntl
import hashlib
import hmac
import json
import os
import re
import sys
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from stat import S_ISDIR
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID


class Refusal(RuntimeError):
    """An enrollment could not safely converge."""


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


UNITS = {
    "developer": {"repo.code": "write", "repo.pulls": "write"},
    "reviewer": {"repo.code": "read", "repo.pulls": "write"},
}
KEY = "CAMPO_FORGEJO_TOKEN"
# Both roles comment on pull requests, so both need write:issue. The team's units
# still cap what each role can do: a reviewer's token can't push code.
# read:user is for the access check's own-approval probe (`check.py`,
# `--probe-own-approval`): it reads `GET /user` to learn its own account and then
# confirms Forgejo refuses that account's approval of its own pull request. The
# delivery reconciler needs no extra scope: the reviews it reads already name the
# account that wrote them, so the author's own approval never counts.
SCOPES = ["write:repository", "write:issue", "read:user"]


def uuid(value: str) -> str:
    if str(UUID(value)) != value:
        raise Refusal("Expected a canonical Paperclip UUID")
    return value


@dataclass(frozen=True)
class Enrollment:
    company: str
    project: str
    agent: str
    role: str
    owner: str
    repo: str
    team: int

    @classmethod
    def approved(
        cls,
        policy: dict[str, Any],
        company: str,
        project: str,
        agent: str,
        role: str,
    ) -> "Enrollment":
        company, project, agent = map(uuid, (company, project, agent))
        row = policy["companies"][company][project]
        owner, repo = row["owner"], row["repo"]
        team = row["teams"][role]
        if (
            role not in UNITS
            or type(team) is not int
            or team <= 0
            or not all(re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", x) for x in (owner, repo))
            or len(set(row["teams"].values())) != len(row["teams"])
        ):
            raise Refusal("Invalid approved repository or role mapping")
        return cls(company, project, agent, role, owner, repo, team)

    @property
    def login(self) -> str:
        return "pc-" + UUID(self.agent).hex

    @property
    def profile(self) -> str:
        return "paperclip-" + self.agent

    @property
    def marker(self) -> str:
        return f"Managed by Paperclip company {self.company} for agent {self.agent}"

    @property
    def repository(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def token_name(self) -> str:
        identity = (
            f"{self.company}/{self.project}/{self.role}/{self.repository}/{self.team}"
        )
        return "campo-" + hashlib.sha256(identity.encode()).hexdigest()[:24]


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
        self.membership = f"/api/v1/teams/{self.e.team}/members/{self.e.login}"
        self.repository = f"/api/v1/repos/{self.e.repository}"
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
        path = f"/api/v1/teams/{self.e.team}"
        _, team = self.forge.call("GET", path)
        repos = list(self.forge.pages(path + "/repos"))
        expected_permission = UNITS[self.e.role]["repo.code"]
        if (
            team.get("permission") != expected_permission
            or team.get("units_map") != UNITS[self.e.role]
            or team.get("includes_all_repositories") is not False
            or team.get("can_create_org_repo") is not False
            or len(repos) != 1
            or repos[0]["full_name"] != self.e.repository
            or repos[0]["private"] is not True
        ):
            raise Refusal("Forgejo team does not match approved repository and role")

    def managed_tokens(self) -> list[dict[str, Any]]:
        return [
            t
            for t in self.forge.pages(self.tokens, authorization=self.basic)
            if t["name"].startswith("campo-")
        ]

    def revoke(self, tokens: list[dict[str, Any]]) -> None:
        for token in tokens:
            token_id = token["id"]
            if type(token_id) is not int or token_id <= 0:
                raise Refusal("Invalid Forgejo token ID")
            self.forge.call(
                "DELETE",
                f"{self.tokens}/{token_id}",
                ok=(204, 404),
                authorization=self.basic,
            )

    def usable(self, value: object) -> bool:
        if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{40}", value):
            return False
        status, repository = self.forge.call(
            "GET",
            self.repository,
            ok=(200, 401, 403, 404),
            authorization="token " + value,
        )
        return (
            status == 200
            and repository["full_name"] == self.e.repository
            and (
                repository["permissions"]["pull"] is True
                and repository["permissions"]["push"] is (self.e.role == "developer")
                and repository["permissions"]["admin"] is False
            )
        )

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

        self.enroll_credential(loaded, store)
        hermes.call(
            "POST",
            "/api/fs/write-text?profile=" + self.e.profile,
            {"path": self.git_config_path, "content": self.git_config},
        )

    def enroll_credential(
        self, load: Callable[[], str | None], store: Callable[[str], None]
    ) -> None:
        self.check_team()
        self.account(create=True)
        tokens = self.managed_tokens()
        if any(t["name"] != self.e.token_name for t in tokens):
            raise Refusal(
                "Existing enrollment differs; retire the original grant before changing it"
            )
        self.forge.call("PUT", self.membership, ok=(204,))
        if len(tokens) == 1 and set(tokens[0].get("scopes") or []) == set(SCOPES):
            value = load()
            if (
                isinstance(value, str)
                and value[-8:] == tokens[0].get("token_last_eight")
                and self.usable(value)
            ):
                return
        # Forgejo returns the plaintext only at issuance. Revoke orphaned tokens before retrying delivery.
        self.revoke(tokens)
        _, issued = self.forge.call(
            "POST",
            self.tokens,
            {
                "name": self.e.token_name,
                "scopes": SCOPES,
                "repositories": [{"owner": self.e.owner, "name": self.e.repo}],
            },
            ok=(201,),
            authorization=self.basic,
        )
        if not self.usable(issued["sha1"]):
            self.revoke([issued])
            raise Refusal("New Forgejo credential failed effective permission check")
        store(issued["sha1"])
        if not hmac.compare_digest(load() or "", issued["sha1"]):
            raise Refusal("Hermes did not retain the issued credential")

    def retire_forgejo(self) -> None:
        if not self.account(create=False):
            return
        try:
            self.revoke(self.managed_tokens())
            if self.managed_tokens():
                raise Refusal("Managed credentials remain after retirement")
        finally:
            self.forge.call("DELETE", self.membership, ok=(204, 404))
            status, _ = self.forge.call("GET", self.membership, ok=(200, 404))
            if status != 404:
                raise Refusal("Managed team membership remains after retirement")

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


def repository_role(approved: dict[str, Any], paperclip_role: str) -> str:
    role = approved["roles"].get(paperclip_role, approved.get("defaultRole"))
    if not isinstance(role, str):
        raise Refusal("The hire's Paperclip role has no approved Forgejo team.")
    return role


def choose_grant(policy: dict[str, Any], event: Event) -> Grant:
    binding = event.binding
    if binding is None:
        raise Refusal("Paperclip did not supply a managed gateway binding")
    managed = json.loads(Path(policy["hermesPolicyFile"]).read_text())
    if managed["companyId"] != event.company:
        raise Refusal("The managed profile belongs to another company policy")
    project = uuid(managed["projectId"])
    approved = policy["companies"][event.company][project]
    role = repository_role(approved, binding["role"])
    enrollment = Enrollment.approved(policy, event.company, project, event.agent, role)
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
        if grant is not None and grant != proposed:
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
        role = repository_role(policy["companies"][company][project], paperclip_role)
        enrollment = Enrollment.approved(
            policy, company, project, str(UUID(int=0)), role
        )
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
    parser.add_argument("--check", nargs=2, metavar=("COMPANY", "ROLE"))
    args = parser.parse_args()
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
