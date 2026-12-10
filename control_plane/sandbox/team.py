"""Connect the sandbox lead, managed Hermes workers and the project repository."""

import fcntl
import json
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from control_plane.sandbox import paperclip_cli
from control_plane.sandbox import vault as knowledge
from control_plane.sandbox.services import Api, ApiError, find_or_create
from control_plane.sandbox.settings import atomic_json

ORGANIZATION = "campo-team"
FORGE_ORIGIN = "http://127.0.0.1:3300"
GIT_ORIGIN = "http://forgejo:3000"
MODEL_BRIDGE = "campo-team"
POLICY = "hermes-profile-policy.json"
REGISTRY = "hermes-runtimes.json"
CAPACITY_SOCKET = "hermes-capacity.sock"
FIRST_UID = 11001
GATEWAY_PORT = 18642
Slot = tuple[int, int, int]


@contextmanager
def deployment_lock(private: Path) -> Iterator[None]:
    with (private / "team-deployment.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def entries(directory: Path, name: str) -> list[dict[str, Any]]:
    path = directory / name
    if not path.is_file():
        return []
    value = json.loads(path.read_text())
    rows: list[dict[str, Any]] = value.get("slots", []) if name == POLICY else value
    return rows


def slot_entry(slot: Slot) -> dict[str, Any]:
    uid, gateway, dashboard = slot
    return {
        "port": gateway,
        "adminUrl": f"http://127.0.0.1:{dashboard}",
        "adminTokenFile": f"/etc/paperclip/secrets/dashboard-{uid}",
    }


def slots(private: Path) -> list[Slot]:
    directory = private / "team"
    output = []
    for row in entries(directory, POLICY) + entries(directory, REGISTRY):
        uid = int(Path(row["adminTokenFile"]).name.removeprefix("dashboard-"))
        dashboard = urlsplit(row["adminUrl"]).port
        if dashboard is None:
            raise RuntimeError("The Hermes Dashboard needs a port.")
        output.append((uid, int(row["port"]), dashboard))
    return output


def workers(private: Path) -> list[str]:
    return [f"slot-{uid}" for uid, _, _ in slots(private)]


def compose(
    root: Path, private: Path, image: str, bridge: Path, *, vault: Path | None = None
) -> dict[str, Any]:
    """Use the same store, worker and Dashboard definitions as managed installs."""
    base = root / "components/agent-runtime/hermes/hire/profile.compose.yml"
    team = private / "team"
    team.mkdir(mode=0o700, exist_ok=True)
    secrets = team / "secrets"
    secrets.mkdir(mode=0o700, exist_ok=True)
    state = team / "grants"
    state.mkdir(mode=0o700, exist_ok=True)
    for filename in (
        "forgejo-agent-access.json",
        POLICY,
        "model.env",
    ):
        path = team / filename
        if not path.exists():
            path.write_text("{}\n" if path.suffix == ".json" else "")
    registry = team / REGISTRY
    if not registry.exists():
        atomic_json(registry, [])
    access = team / "forgejo-agent-access.json"
    grants = json.loads(access.read_text())
    grants["hermesRuntimeRegistryFile"] = f"/etc/paperclip/{REGISTRY}"
    grants.update(
        hermesPolicyFile=f"/etc/paperclip/{POLICY}",
        stateDirectory="/var/lib/campo/forgejo-access",
    )
    for projects in grants.setdefault("companies", {}).values():
        for project in projects.values():
            project.update(roles={}, defaultRole="developer")
    atomic_json(access, grants)
    settings = {
        "HERMES_PROFILE_IMAGE": image,
        "HERMES_PROFILE_UID": str(FIRST_UID),
        "HERMES_PROFILE_GID": str(FIRST_UID),
        "HERMES_PROFILE_GATEWAY_PORT": str(GATEWAY_PORT),
        "PAPERCLIP_TASK_BRIDGE_DIR": str(bridge),
        "HERMES_ADMIN_TOKEN_FILE": str(secrets / f"dashboard-{FIRST_UID}"),
    }
    env = private / "paperclip.env"
    existing = [
        line
        for line in env.read_text().splitlines()
        if line.partition("=")[0] not in settings
    ]
    env.write_text(
        "\n".join(existing + [f"{k}={v}" for k, v in settings.items()]) + "\n"
    )
    server = {
        "environment": {
            "PAPERCLIP_HERMES_PROFILE_POLICY_FILE": f"/etc/paperclip/{POLICY}",
            "PAPERCLIP_HERMES_RUNTIME_REGISTRY": f"/etc/paperclip/{REGISTRY}",
            "PAPERCLIP_HERMES_CAPACITY_SOCKET": f"/etc/paperclip/{CAPACITY_SOCKET}",
            "CAMPO_FORGEJO_ACCESS_POLICY_FILE": "/etc/paperclip/forgejo-agent-access.json",
        },
        "volumes": [
            f"{team}:/etc/paperclip:ro",
            f"{state}:/var/lib/campo/forgejo-access",
            f"{root}/components/forge/forgejo/agent-access:/app/server/campo-plugins/forgejo-agent-access:ro",
        ],
        "networks": {
            "default": {},
            "gateways": {"aliases": ["paperclip", "campo-hermes"]},
            "team-model": {"gw_priority": 1},
        },
    }
    services: dict[str, Any] = {"server": server}
    volumes: dict[str, dict[str, Any]] = {}
    overlay = {"services": services, "volumes": volumes}
    for slot in slots(private):
        register_services(overlay, base, team, slot, vault=vault)
    return {
        **overlay,
        "networks": {
            "team-model": {
                "driver": "bridge",
                "driver_opts": {"com.docker.network.bridge.name": MODEL_BRIDGE},
            }
        },
    }


def register_services(
    overlay: dict[str, Any],
    base: Path,
    team: Path,
    slot: Slot,
    *,
    vault: Path | None = None,
) -> None:
    uid, port, admin_port = slot
    prefix = f"slot-{uid}"
    store = prefix + "-store"
    supervisor = prefix + "-supervisor"
    overlay["volumes"].update({store: {}, supervisor: {}})
    services = overlay["services"]
    data = {
        "type": "volume",
        "source": store,
        "target": "/opt/data",
        "volume": {"subpath": "active"},
    }
    key = team / "secrets" / f"dashboard-{uid}"
    if not key.is_file():
        key.write_text(secrets.token_hex(32) + "\n")
        key.chmod(0o600)
    # The Dashboard has a separate UID and gets only its own token. Paperclip
    # keeps the management copy on its private mount.
    dashboard_key = key.with_suffix(".dashboard")
    if not dashboard_key.is_file():
        dashboard_key.write_bytes(key.read_bytes())
        dashboard_key.chmod(0o444)
    services[store] = {
        "extends": {"file": str(base), "service": "store"},
        "entrypoint": [
            "install",
            "-d",
            "-m",
            "0700",
            "-o",
            str(uid),
            "-g",
            str(uid),
            "/var/lib/hermes-slot/active",
            "/var/lib/hermes-slot/retired",
        ],
        "volumes": [f"{store}:/var/lib/hermes-slot"],
    }
    services[prefix] = {
        "extends": {
            "file": str(base.with_name("worker.compose.yml")),
            "service": "hermes",
        },
        "network_mode": "service:server",
        "restart": "unless-stopped",
        "environment": {"HERMES_UID": str(uid), "HERMES_GID": str(uid)},
        "env_file": [str(team / "model.env")],
        "depends_on": {store: {"condition": "service_completed_successfully"}},
        "volumes": [
            data,
            f"{supervisor}:/run/hermes-service",
            f"{base.with_name('report.py')}:/opt/native-hire/report.py:ro",
            *paperclip_cli.mounts(team.parent),
        ],
    }
    knowledge.bind_worker(services[prefix], vault)
    trust = team.parent / "zulip-trust.pem"
    if trust.is_file():
        # urllib and requests read process-level trust settings. Share the public
        # CA with the worker, while the named profile keeps its own bot key.
        target = "/run/zulip-trust.pem"
        services[prefix]["environment"].update(
            SSL_CERT_FILE=target, REQUESTS_CA_BUNDLE=target
        )
        services[prefix]["volumes"].append(f"{trust}:{target}:ro")
    services[prefix + "-dashboard"] = {
        "extends": {"file": str(base), "service": "dashboard"},
        "network_mode": f"service:{prefix}",
        "restart": "unless-stopped",
        "user": f"{uid}:{uid}",
        "command": [
            "dashboard",
            "--host",
            "127.0.0.1",
            "--port",
            str(admin_port),
            "--no-open",
        ],
        "healthcheck": {
            "test": [
                "CMD",
                "/opt/hermes/.venv/bin/python",
                "-c",
                "import socket; "
                f"socket.create_connection(('127.0.0.1', {admin_port}), timeout=1).close()",
            ],
            "interval": "1s",
            "timeout": "2s",
            "retries": 30,
            # The dashboard checks the Hermes install before it listens. With every
            # slot starting at once after an image rebuild, a 3-CPU guest took about
            # 70 s, so 30 one-second retries marked it unhealthy and Compose --wait
            # failed the upgrade. Failures inside the start period don't count, and
            # the container still turns healthy on its first successful check.
            "start_period": "300s",
        },
        "environment": {
            "GATEWAY_HEALTH_URL": f"http://127.0.0.1:{port}/health",
            # Slot Dashboards share one loopback. Without this, the Dashboard
            # writes its admin token into the page it serves on 127.0.0.1, so any
            # teammate on the shared network could read it. A non-loopback public
            # URL turns on the login gate, which withholds the token from the page
            # and still accepts it as a Bearer credential for Paperclip. The host
            # is a reserved name and is never contacted.
            "HERMES_DASHBOARD_PUBLIC_URL": "https://dashboard.invalid",
        },
        "volumes": [
            data,
            f"{store}:/var/lib/hermes-slot",
            f"{supervisor}:/run/hermes-service",
            f"{dashboard_key}:/run/secrets/hermes-admin:ro",
        ],
    }


def configure(
    directory: Path, company: str, project: str, port: int, profile: dict[str, Any]
) -> None:
    atomic_json(
        directory / "hermes-profile-policy.json",
        {
            "companyId": company,
            "projectId": project,
            "gatewayHost": "http://127.0.0.1",
            "paperclipApiUrl": f"http://127.0.0.1:{port}",
            "allowReportingLineHires": True,
            "profileConfig": profile,
            "slots": entries(directory, POLICY),
        },
    )


def organization(api: Api) -> None:
    try:
        row = api.object(f"/api/v1/orgs/{ORGANIZATION}")
    except ApiError as error:
        if error.status != 404:
            raise
        row = api.call(
            "/api/v1/orgs",
            {
                "username": ORGANIZATION,
                "visibility": "private",
                "description": "Campo sandbox managed repository access",
            },
        )
    if (
        row["description"] != "Campo sandbox managed repository access"
        or row["visibility"] != "private"
    ):
        raise RuntimeError(
            "The sandbox Forgejo organization is not the Campo team organization."
        )


def repository_team(api: Api, repository: str) -> int:
    units = {"repo.code": "write", "repo.pulls": "write"}
    # Reuse the repository team from older sandboxes regardless of Paperclip role.
    name = f"{repository}-developer"
    row = find_or_create(
        api,
        f"/api/v1/orgs/{ORGANIZATION}/teams",
        name,
        {
            "permission": "write",
            "units": list(units),
            "units_map": units,
            "includes_all_repositories": False,
            "can_create_org_repo": False,
        },
    )
    if (
        row["permission"] != "write"
        or row["units_map"] != units
        or row["includes_all_repositories"]
        or row["can_create_org_repo"]
    ):
        raise RuntimeError(f"Forgejo team {name} has different permissions.")
    route = f"/api/v1/teams/{row['id']}/repos"
    linked = api.call(route)
    full_name = f"{ORGANIZATION}/{repository}"
    if linked and [repo["full_name"] for repo in linked] != [full_name]:
        raise RuntimeError(f"Forgejo team {name} covers another repository.")
    api.call(f"{route}/{full_name}", {}, method="PUT")
    return int(row["id"])


def admitted_repository(directory: Path) -> str | None:
    policy = directory / "forgejo-agent-access.json"
    if not policy.is_file():
        return None
    approved = json.loads(policy.read_text()).get("companies", {})
    repositories = {
        str(project["repo"])
        for projects in approved.values()
        for project in projects.values()
    }
    if len(repositories) > 1:
        raise RuntimeError("The sandbox team policy admits more than one repository.")
    return next(iter(repositories), None)


def paperclip_owner(directory: Path, managed: dict[str, Any]) -> Api:
    from control_plane.sandbox.install import EMAIL

    paperclip = Api(managed["paperclipApiUrl"])
    paperclip.call(
        "/api/auth/sign-in/email",
        {
            "email": EMAIL,
            "password": (directory.parent / "paperclip-password").read_text().strip(),
        },
    )
    return paperclip


def admit_repository(directory: Path, forge: Api, repository: str) -> None:
    managed = json.loads((directory / POLICY).read_text())
    company, project = managed["companyId"], managed["projectId"]
    paperclip = paperclip_owner(directory, managed)
    workspace = f"/api/projects/{project}/workspaces"
    repository_url = f"{GIT_ORIGIN}/{ORGANIZATION}/{repository}.git"
    entries = paperclip.call(workspace)
    if not any(
        row["repoUrl"] == repository_url and row["repoRef"] == "main" for row in entries
    ):
        if entries:
            raise RuntimeError(
                "The Paperclip project already has a different workspace."
            )
        paperclip.call(
            workspace,
            {
                "name": repository,
                "sourceType": "git_repo",
                "repoUrl": repository_url,
                "repoRef": "main",
                "defaultRef": "main",
                "isPrimary": True,
            },
        )
    operator = directory / "secrets/operator"
    if not operator.is_file():
        token = forge.call(
            "/api/v1/users/owner/tokens",
            {
                "name": "campo-managed-repository-access",
                "scopes": ["all"],
            },
        )
        operator.write_text(token["sha1"] + "\n")
        operator.chmod(0o600)
    seed = directory / "secrets/seed"
    if not seed.is_file():
        seed.write_text(secrets.token_hex(32) + "\n")
        seed.chmod(0o600)
    atomic_json(
        directory / "forgejo-agent-access.json",
        {
            "forgejoOrigin": FORGE_ORIGIN,
            # Agents reach Forgejo by this name, so their Git credential helper uses it.
            "gitOrigin": GIT_ORIGIN,
            "operatorTokenFile": "/etc/paperclip/secrets/operator",
            "setupSeedFile": "/etc/paperclip/secrets/seed",
            "hermesPolicyFile": f"/etc/paperclip/{POLICY}",
            "hermesRuntimeRegistryFile": f"/etc/paperclip/{REGISTRY}",
            "stateDirectory": "/var/lib/campo/forgejo-access",
            "companies": {
                company: {
                    project: {
                        "owner": ORGANIZATION,
                        "repo": repository,
                        "teams": {"developer": repository_team(forge, repository)},
                        "roles": {},
                        "defaultRole": "developer",
                    }
                }
            },
        },
    )
