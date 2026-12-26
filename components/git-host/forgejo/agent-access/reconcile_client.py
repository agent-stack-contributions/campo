"""HTTP client and reconciler for managed Forgejo accounts."""

import base64
import hmac
import http.client
import json
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

if TYPE_CHECKING:
    import tokens
    from policy import Enrollment, Refusal
    from tokens import KEY
else:
    _prefix = f"{__package__}." if __package__ else ""
    _policy = import_module(f"{_prefix}policy")
    tokens = import_module(f"{_prefix}tokens")
    Enrollment = _policy.Enrollment
    Refusal = _policy.Refusal
    KEY = tokens.KEY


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
        except (http.client.HTTPException, OSError, ValueError):
            # HTTPException covers a dropped/garbled response (for
            # example IncompleteRead or BadStatusLine) after the server
            # may have committed the request. Converting it to Refusal
            # lets callers run their rollback instead of leaking a raw
            # transport error that skips it.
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

    @property
    def tokens(self) -> str:
        return f"/api/v1/users/{self.e.login}/tokens"

    @property
    def env(self) -> dict[str, str]:
        return {"profile": self.e.profile, "key": KEY}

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

    def sync_teams(self) -> list[tuple[str, str, dict[str, Any]]]:
        return tokens.sync_teams(self)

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

        def write_git_config() -> None:
            hermes.call(
                "POST",
                "/api/fs/write-text?profile=" + self.e.profile,
                {"path": self.git_config_path, "content": self.git_config},
            )

        self.enroll_credential(loaded, store, post_sync=write_git_config)

    def enroll_credential(
        self,
        load: Callable[[], str | None],
        store: Callable[[str], None],
        *,
        post_sync: Callable[[], None] | None = None,
    ) -> None:
        tokens.enroll(self, load, store, post_sync=post_sync)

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
class Grant:  # pylint: disable=too-many-instance-attributes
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
