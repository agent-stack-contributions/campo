"""Use the project's Forgejo enrollment for the standing sandbox lead."""

import json
import time
from importlib import import_module
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from control_plane.sandbox import team
from control_plane.sandbox.install import PROFILE
from control_plane.sandbox.services import Api, container, docker

PROFILE_ENV = """
import json
import sys
from hermes_cli.config import load_env, remove_env_value, save_env_value

key = "CAMPO_FORGEJO_TOKEN"
value = json.load(sys.stdin)
if isinstance(value, dict):
    current = load_env()
    for name, item in value.items():
        if current.get(name) == item:
            continue
        if item is None:
            remove_env_value(name)
        else:
            save_env_value(name, item)
    if any(load_env().get(name) != item for name, item in value.items()):
        raise RuntimeError("The lead profile environment did not update.")
    print(json.dumps(any(current.get(name) != item for name, item in value.items())))
elif value is not None:
    save_env_value(key, value)
else:
    print(json.dumps(load_env().get(key)))
"""


# Hermes refuses to save GIT_CONFIG_* variables, so the helper goes in the profile's Git config.
GIT_CONFIG = """
import sys
from pathlib import Path

path = Path(sys.argv[1])
path.write_text(sys.stdin.read())
path.chmod(0o600)
"""


ACCESS_MODULE = "components.git-host.forgejo.agent-access.reconcile"


def grant(
    directory: Path,
    repository: str,
    *,
    saved_only: bool = False,
    owner: Api | None = None,
) -> Any:
    """Resolve the shared grant for the verified standing lead."""
    access = import_module(ACCESS_MODULE)
    policy = json.loads((directory / team.POLICY).read_text())
    access_policy = json.loads((directory / "forgejo-agent-access.json").read_text())
    lead = Api(policy["paperclipApiUrl"])
    lead.headers["Authorization"] = (
        "Bearer "
        + access.read_secret(str(directory.parent / "paperclip-lead-key")).decode()
    )
    # Wait for Paperclip before the first lead lookup on a vault apply.
    owner = owner or team.paperclip_owner(directory, policy)
    identity = lead.object("/api/agents/me")
    agent = owner.object("/api/agents/" + access.uuid(identity["id"]))
    project = owner.object("/api/projects/" + access.uuid(policy["projectId"]))
    if (
        agent["companyId"] != policy["companyId"]
        or project["leadAgentId"] != agent["id"]
        or agent["adapterType"] != "hermes_gateway"
        or agent["adapterConfig"].get("apiBaseUrl") != "https://campo-hermes:8443"
        or agent["adapterConfig"].get("managedProfile")
        or agent["lifecycleState"] != "ready"
    ):
        raise RuntimeError(
            "The saved lead key is not bound to the standing Hermes gateway."
        )
    if access_policy.get("version") == 2:
        keys = (access_policy, policy["companyId"], policy["projectId"], agent["id"])
        enrollment = access.Enrollment.for_agent(*keys, agent.get("metadata") or {})
        if saved_only and enrollment != access.Enrollment.for_agent(*keys):
            raise RuntimeError("The standing lead grant changed; apply it first.")
    else:
        if saved_only:
            raise RuntimeError("The standing lead needs the shared grant policy.")
        # An older guest can restore its model before apply migrates the policy.
        enrollment = access.Enrollment.approved(
            access_policy,
            policy["companyId"],
            policy["projectId"],
            agent["id"],
            "developer",
        )
    if enrollment.repository != f"{team.ORGANIZATION}/{repository}":
        raise RuntimeError(
            "The standing lead grant does not match the admitted repository."
        )
    return enrollment


def reconciler_for(directory: Path, origin: str, enrollment: Any) -> Any:
    access = import_module(ACCESS_MODULE)
    operator = access.read_secret(str(directory / "secrets/operator")).decode()
    return access.Reconciler(
        access.Api(origin, "Authorization", "token " + operator),
        None,
        enrollment,
        access.read_secret(str(directory / "secrets/seed")),
        team.GIT_ORIGIN,
    )


def enroll(
    directory: Path, forge: Api, repository: str, *, owner: Api | None = None
) -> None:
    enrollment = grant(directory, repository, owner=owner)
    reconciler = reconciler_for(directory, forge.origin, enrollment)
    target = container("hermes", PROFILE)
    issued = None

    def store(value: str) -> None:
        nonlocal issued
        profile_env(value)
        issued = (value[-8:], int(time.time()))

    post_sync_ran = False

    def post_sync() -> None:
        # Inside enroll_credential's rollback guard: a failure here
        # (including the final git-config write) restores the patched
        # teams instead of leaving a synced team and a stored token
        # with no git-config. A retry re-syncs and reuses the stored
        # credential.
        nonlocal post_sync_ran
        post_sync_ran = True
        if enrollment.version == 2 and issued:
            from control_plane.sandbox import access_check

            access_check.record_enrollment(directory.parent, enrollment.agent, *issued)
        if enrollment.version == 2 and not enrollment.grants:
            profile_env("")
        docker(
            "exec",
            "-i",
            "--user",
            "hermes",
            target,
            "python",
            "-c",
            GIT_CONFIG,
            f"/opt/data/profiles/{PROFILE}/home/.gitconfig",
            data=reconciler.git_config
            if enrollment.version == 1 or enrollment.grants
            else "",
        )

    reconciler.enroll_credential(profile_token, store, post_sync=post_sync)
    if not post_sync_ran:
        # enroll_credential returned via the early empty-grants retire
        # path, which runs no post_sync and patches no teams; still run
        # the local cleanup (clear the token, empty the git-config).
        post_sync()


def profile_env(value: str | dict[str, str | None] | None = None) -> str:
    """Read or write the standing lead's Hermes profile environment."""
    return docker(
        "exec",
        "-i",
        "--user",
        "hermes",
        "-e",
        f"HERMES_HOME=/opt/data/profiles/{PROFILE}",
        "--workdir",
        "/opt/hermes",
        container("hermes", PROFILE),
        "python",
        "-c",
        PROFILE_ENV,
        data=json.dumps(value),
    )


def restart_profile() -> None:
    docker("restart", container("hermes", PROFILE))


def re_enroll(
    private: Path, forge_endpoint: str | None, *, owner: Api | None = None
) -> None:
    """Restore the standing lead's Forgejo token when a repo is already admitted."""
    directory = private / "team"
    if not (directory / team.POLICY).is_file():
        return
    repository = team.admitted_repository(directory)
    if not repository:
        return
    # Sandbox Forgejo is always published on loopback with an explicit port (matching
    # finish_team_upgrade). Abort apply rather than warning on a missing port: silently
    # skipping would leave the standing lead without Forgejo access until doctor runs.
    # A future remote or portless Forgejo endpoint would need a full-URL path here.
    forge_port = urlsplit(forge_endpoint or "").port
    if forge_port is None:
        raise RuntimeError("The sandbox Forgejo endpoint has no port.")
    forge = Api(f"http://127.0.0.1:{forge_port}")
    if owner is None:
        enroll(directory, forge, repository)
    else:
        enroll(directory, forge, repository, owner=owner)


def profile_token() -> str | None:
    """Read the credential the standing lead actually uses."""
    value = json.loads(profile_env())
    return value if isinstance(value, str) and value else None
