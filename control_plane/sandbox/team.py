"""Connect the sandbox lead, managed Hermes workers and the project repository."""

import json
import secrets
from importlib import import_module
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from control_plane.sandbox import compute, experiments, paperclip_cli, relay, vault
from control_plane.sandbox.deployment_lock import deployment_lock as deployment_lock
from control_plane.sandbox.install_time import current as install_waits
from control_plane.sandbox.services import Api, ApiError, find_or_create
from control_plane.sandbox.settings import atomic_json
from control_plane.sandbox.worker_limits import compose as worker_limits

# Shared with the agent-access reconciler: one UNITS definition.
tokens = import_module("components.git-host.forgejo.agent-access.tokens")

ORGANIZATION = "campo-team"
FORGE_ORIGIN = "http://127.0.0.1:3300"
GIT_ORIGIN = "http://forgejo:3000"
MODEL_BRIDGE = "campo-team"
POLICY = "hermes-profile-policy.json"
REGISTRY = "hermes-runtimes.json"
CAPACITY_SOCKET = "hermes-capacity.sock"
FIRST_UID = 11001
GATEWAY_PORT = 18642
ZONE_PRIVATE = "private"
ZONE_RESEARCH = "research"
Slot = tuple[int, int, int]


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


def paperclip_port(directory: Path) -> int:
    """The loopback port Paperclip listens on, as its own policy records it."""
    policy = directory / POLICY
    if not policy.is_file():
        return relay.DEFAULT_REPORTS
    url = json.loads(policy.read_text()).get("paperclipApiUrl")
    port = urlsplit(str(url)).port if url else None
    return int(port) if port else relay.DEFAULT_REPORTS


def research_network() -> dict[str, Any]:
    """The bridge a research slot joins, named for the rule that opens it."""
    return {
        "driver": "bridge",
        "driver_opts": {"com.docker.network.bridge.name": relay.RESEARCH_BRIDGE},
    }


def place_research(
    overlay: dict[str, Any], worker: dict[str, Any], boundary: relay.Relay
) -> None:
    """Move one worker onto the research bridge, behind its own relay.

    Only the relay connects the worker to its ports in Paperclip. The worker
    never joins `campo-team`, so it cannot reach private services directly.
    """
    worker.pop("network_mode", None)
    worker["networks"] = [relay.RESEARCH_BRIDGE]
    # The guest resolver, because split.nft closes the loopback stub.
    worker["dns"] = [relay.RESEARCH_DNS]
    worker["labels"] = {vault.ZONE_LABEL: ZONE_RESEARCH}
    relay.attach(overlay["services"], overlay["volumes"], boundary)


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


def compose(  # noqa: PLR0913 -- the slot, its mounts and its zone all shape it.
    root: Path,
    private: Path,
    image: str,
    bridge: Path,
    *,
    mounts: object = None,
    zones: dict[int, str] | None = None,
    research_vault: str | None = None,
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
            # Keep Paperclip's socket wait aligned with capacity.py's scaled Compose wait.
            "PAPERCLIP_HERMES_CAPACITY_TIMEOUT_MS": f"{install_waits().capacity * 1000}",
            "CAMPO_FORGEJO_ACCESS_POLICY_FILE": "/etc/paperclip/forgejo-agent-access.json",
        },
        "volumes": [
            f"{team}:/etc/paperclip:ro",
            f"{state}:/var/lib/campo/forgejo-access",
            f"{root}/components/git-host/forgejo/agent-access:/app/server/campo-plugins/forgejo-agent-access:ro",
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
    if research_vault is None:
        # The saved policy is what the next apply deploys, so a first render
        # reads the same vault without the caller having to hand it over.
        from control_plane.sandbox import zone_placement

        research_vault = vault.research_vault(zone_placement.saved_policy(team))
    placed = zones or {}
    for slot in slots(private):
        register_services(
            overlay,
            base,
            team,
            slot,
            mounts=mounts,
            zone=placed.get(slot[0], ZONE_PRIVATE),
            research_vault=research_vault,
        )
    networks: dict[str, Any] = {
        "team-model": {
            "driver": "bridge",
            "driver_opts": {"com.docker.network.bridge.name": MODEL_BRIDGE},
        }
    }
    # The research bridge exists as soon as one slot needs it, and never for a
    # sandbox that leaves `network_zones` out.
    if ZONE_RESEARCH in placed.values():
        networks[relay.RESEARCH_BRIDGE] = research_network()
    return {**overlay, "networks": networks}


def register_services(  # noqa: PLR0913 -- deployment inputs plus shared-folder policy
    overlay: dict[str, Any],
    base: Path,
    team: Path,
    slot: Slot,
    *,
    mounts: object = None,
    zone: str = "private",
    research_vault: str = "none",
) -> None:
    uid, port, admin_port = slot
    prefix = f"slot-{uid}"
    store = prefix + "-store"
    supervisor = prefix + "-supervisor"
    overlay["volumes"].update({store: {}, supervisor: {}})
    services = overlay["services"]
    if zone != ZONE_RESEARCH:
        # A slot that leaves the research bridge keeps the relay of its old
        # placement in the file unless both halves are dropped here. Each half
        # borrows another container's network namespace, so leaving one behind
        # would outlive the slot it was built for.
        for half in (relay.slot_service(uid), relay.server_service(uid)):
            services.pop(half, None)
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
        **worker_limits(overlay),
        "extends": {
            "file": str(base.with_name("worker.compose.yml")),
            "service": "hermes",
        },
        "network_mode": "service:server",
        "restart": "unless-stopped",
        "environment": {"HERMES_UID": str(uid), "HERMES_GID": str(uid)},
        "env_file": [str(team / "model.env")],
        "depends_on": {
            store: {"condition": "service_completed_successfully"},
            "server": {"condition": "service_healthy"},
        },
        "volumes": [
            data,
            f"{supervisor}:/run/hermes-service",
            f"{base.with_name('report.py')}:/opt/native-hire/report.py:ro",
            f"{base.with_name('campo_tool.py')}:/usr/local/bin/campo-tool:ro",
            *paperclip_cli.mounts(team.parent),
        ],
    }
    vault.bind_worker(
        services[prefix], mounts, prefix, zone=zone, research_vault=research_vault
    )
    if zone == ZONE_RESEARCH:
        place_research(
            overlay,
            services[prefix],
            relay.Relay(uid, port, admin_port, paperclip_port(team), team),
        )
    elif compute.SERVICE in services:
        compute.worker(services[prefix], services[compute.SERVICE], base.parents[4])
    if zone != "research" and experiments.SERVICE in services:
        experiments.apply_worker(services[prefix], team.parent, prefix)
    trust = team.parent / "zulip-trust.pem"
    if trust.is_file():
        # urllib and requests read process-level trust settings. Share the public
        # CA with the worker, while the named profile keeps its own bot key.
        target = "/run/zulip-trust.pem"
        services[prefix]["environment"].update(
            SSL_CERT_FILE=target, REQUESTS_CA_BUNDLE=target
        )
        services[prefix]["volumes"].append(f"{trust}:{target}:ro")
    from control_plane.sandbox import approvals, dashboard_lease

    services[prefix + "-dashboard"] = {
        **dashboard_lease.dashboard_settings(approvals.mode(team.parent)),
        "extends": {"file": str(base), "service": "dashboard"},
        "network_mode": f"service:{prefix}",
        "depends_on": {prefix: {"condition": "service_healthy"}},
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
            # Use a lightweight bash TCP probe instead of spawning Python every second;
            # start_interval keeps cold-start readiness fast inside start_period while
            # staggering the steady-state interval avoids synchronized bursts across slots.
            "test": [
                "CMD",
                "bash",
                "-c",
                f"exec 3<>/dev/tcp/127.0.0.1/{admin_port}",
            ],
            "interval": f"{30 + (uid % 5) * 3}s",
            # start_interval requires Docker >= 25.0 and Compose >= 2.20.2 (guest pins
            # 29.10.0 / 5.8.0); older pins reject it or wait for the steady interval.
            "start_interval": "2s",
            "timeout": "2s",
            "retries": 3,
            # The dashboard checks the Hermes install before it listens. With every
            # slot starting at once after an image rebuild, a 3-CPU guest took about
            # 70 s. start_interval keeps startup probing fast inside start_period and
            # the container turns healthy on its first successful check.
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


def repository_team(api: Api, repository: str, role: str = "developer") -> int:
    # Shared with tokens.UNITS (target shape, in team_sync.py). Create with
    # only pre-repo.actions units: Forgejo may derive permission from the
    # lowest unit, so repo.actions: read could return "read" for a
    # developer team. enroll then adds repo.actions; other drift refuses.
    units = dict(tokens.UNITS[role])
    permission = units["repo.code"]
    create = {key: level for key, level in units.items() if key != "repo.actions"}
    # Reuse the repository team from older sandboxes regardless of Paperclip role.
    name = f"{repository}-{role}"
    row = find_or_create(
        api,
        f"/api/v1/orgs/{ORGANIZATION}/teams",
        name,
        {
            "permission": permission,
            "units": list(create),
            "units_map": create,
            "includes_all_repositories": False,
            "can_create_org_repo": False,
        },
    )
    if (
        row.get("permission") != permission
        or row.get("units_map") not in (units, create)
        or row.get("includes_all_repositories")
        or row.get("can_create_org_repo")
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
    value = json.loads(policy.read_text())
    if value.get("version") == 2:
        return str(value["primaryRepository"])
    approved = value.get("companies", {})
    repositories = {
        str(row["repo"]) for projects in approved.values() for row in projects.values()
    }
    if len(repositories) > 1:
        raise RuntimeError(
            "The legacy sandbox team policy admits more than one repository."
        )
    return next(iter(repositories), None)


def paperclip_owner(directory: Path, managed: dict[str, Any]) -> Api:
    from control_plane.sandbox.install import EMAIL
    from control_plane.sandbox.services import sign_in_paperclip, wait

    paperclip = Api(managed["paperclipApiUrl"])
    password = (directory.parent / "paperclip-password").read_text().strip()
    # After a VM restart the guest can resume apply before Paperclip listens.
    wait(
        "Paperclip health",
        lambda: paperclip.object("/api/health"),
        lambda health: health.get("status") == "ok",
    )
    sign_in_paperclip(paperclip, EMAIL, password)
    return paperclip


def admit_repository(directory: Path, forge: Api, repository: str) -> None:
    from control_plane.sandbox import repository_access

    repository_access.configure(
        directory, forge, repository_access.saved(directory), repository
    )


def apply_slot_settings(
    private: Path, vars_: dict[str, Any], tools: Path, services: list[str]
) -> None:
    from control_plane.sandbox import install

    if not services:
        return
    scoped = vars_ | {
        "stack_components": {"paperclip": vars_["stack_components"]["paperclip"]},
        "stack_sensitive": {"paperclip": vars_["stack_sensitive"]["paperclip"]},
        "stack_apply_services": services,
    }
    install.play(scoped, tools=tools, inventory=private / "team-inventory.json")
