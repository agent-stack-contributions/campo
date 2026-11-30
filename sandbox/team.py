"""Connect the sandbox lead, managed Hermes slots and its project repository."""

import json
import secrets
from pathlib import Path
from typing import Any

from sandbox.services import Api, ApiError, find_or_create
from sandbox.settings import atomic_json

ORGANIZATION = "campo-team"
FORGE_ORIGIN = "http://127.0.0.1:3300"
GIT_ORIGIN = "http://forgejo:3000"
MODEL_BRIDGE = "campo-team"
TEAM_ROLES = {"engineer": "developer", "qa": "reviewer"}
SLOTS = ((11001, 18642, 9119), (11002, 18643, 9120))
WORKERS = [f"slot-{uid}" for uid, _, _ in SLOTS]


def compose(root: Path, private: Path, image: str, bridge: Path) -> dict[str, Any]:
    """Use the same store, worker and Dashboard definitions as managed installs."""
    base = root / "examples/native-hermes-hire/profile.compose.yml"
    team = private / "team"
    team.mkdir(mode=0o700, exist_ok=True)
    secrets = team / "secrets"
    secrets.mkdir(mode=0o700, exist_ok=True)
    state = team / "grants"
    state.mkdir(mode=0o700, exist_ok=True)
    for filename in (
        "forgejo-agent-access.json",
        "hermes-profile-policy.json",
        "model.env",
    ):
        path = team / filename
        if not path.exists():
            path.write_text("{}\n" if path.suffix == ".json" else "")
    settings = {
        "HERMES_PROFILE_IMAGE": image,
        "HERMES_PROFILE_UID": "11001",
        "HERMES_PROFILE_GID": "11001",
        "HERMES_PROFILE_GATEWAY_PORT": "18642",
        "PAPERCLIP_TASK_BRIDGE_FILE": str(bridge),
        "HERMES_ADMIN_TOKEN_FILE": str(secrets / "dashboard-11001"),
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
            "PAPERCLIP_HERMES_PROFILE_POLICY_FILE": "/etc/paperclip/hermes-profile-policy.json",
            "CAMPO_FORGEJO_ACCESS_POLICY_FILE": "/etc/paperclip/forgejo-agent-access.json",
        },
        "volumes": [
            f"{team}:/etc/paperclip:ro",
            f"{state}:/var/lib/campo/forgejo-access",
            f"{root}/recipes/forgejo-agent-access:/app/server/campo-plugins/forgejo-agent-access:ro",
        ],
        "networks": {
            "default": {},
            "gateways": {"aliases": ["paperclip", "campo-hermes"]},
            "team-model": {"gw_priority": 1},
        },
    }
    services: dict[str, Any] = {"server": server}
    volumes: dict[str, dict[str, Any]] = {}
    for uid, port, admin_port in SLOTS:
        append_slot(services, base, team, (uid, port, admin_port))
        volumes.update({f"slot-{uid}-store": {}, f"slot-{uid}-supervisor": {}})
    return {
        "services": services,
        "volumes": volumes,
        "networks": {
            "team-model": {
                "driver": "bridge",
                "driver_opts": {"com.docker.network.bridge.name": MODEL_BRIDGE},
            }
        },
    }


def append_slot(
    services: dict[str, Any], base: Path, team: Path, slot: tuple[int, int, int]
) -> None:
    uid, port, admin_port = slot
    prefix = f"slot-{uid}"
    store = prefix + "-store"
    supervisor = prefix + "-supervisor"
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
        ],
    }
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
        "environment": {"GATEWAY_HEALTH_URL": f"http://127.0.0.1:{port}/health"},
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
            "slots": [
                {
                    "port": gateway,
                    "adminUrl": f"http://127.0.0.1:{dashboard}",
                    "adminTokenFile": f"/etc/paperclip/secrets/dashboard-{uid}",
                }
                for uid, gateway, dashboard in SLOTS
            ],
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


def team_ids(api: Api, name: str) -> dict[str, int]:
    route = f"/api/v1/orgs/{ORGANIZATION}/teams"
    output = {}
    for role, code in (("developer", "write"), ("reviewer", "read")):
        team = find_or_create(
            api,
            route,
            f"{name}-{role}",
            {
                "permission": code,
                "units": ["repo.code", "repo.pulls"],
                "units_map": {"repo.code": code, "repo.pulls": "write"},
                "includes_all_repositories": False,
                "can_create_org_repo": False,
            },
        )
        if (
            team["permission"] != code
            or team["units_map"] != {"repo.code": code, "repo.pulls": "write"}
            or team["includes_all_repositories"]
            or team["can_create_org_repo"]
        ):
            raise RuntimeError(f"Forgejo team {name}-{role} has different permissions.")
        linked = api.call(f"/api/v1/teams/{team['id']}/repos")
        if linked and [repo["full_name"] for repo in linked] != [
            f"{ORGANIZATION}/{name}"
        ]:
            raise RuntimeError(f"Forgejo team {name}-{role} covers another repository.")
        api.call(
            f"/api/v1/teams/{team['id']}/repos/{ORGANIZATION}/{name}", {}, method="PUT"
        )
        output[role] = team["id"]
    return output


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
    from sandbox.install import EMAIL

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
    managed = json.loads((directory / "hermes-profile-policy.json").read_text())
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
            "operatorTokenFile": "/etc/paperclip/secrets/operator",
            "setupSeedFile": "/etc/paperclip/secrets/seed",
            "hermesPolicyFile": "/etc/paperclip/hermes-profile-policy.json",
            "stateDirectory": "/var/lib/campo/forgejo-access",
            "companies": {
                company: {
                    project: {
                        "owner": ORGANIZATION,
                        "repo": repository,
                        "teams": team_ids(forge, repository),
                        "roles": TEAM_ROLES,
                    }
                }
            },
        },
    )
