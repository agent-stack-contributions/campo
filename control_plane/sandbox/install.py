"""Prepare the sandbox's inventory and run the existing Campo playbooks in its VM."""

import json
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from control_plane.sandbox import (
    actions,
    approvals,
    capacity,
    models,
    organization,
    packages,
    paperclip_cli,
    team,
    vault,
)
from control_plane.sandbox.guest_network import (
    INTERNET as INTERNET,
)
from control_plane.sandbox.guest_network import (
    INTERNET_MARKER as INTERNET_MARKER,
)
from control_plane.sandbox.guest_network import (
    OFFLINE as OFFLINE,
)
from control_plane.sandbox.guest_network import (
    OFFLINE_MARKER as OFFLINE_MARKER,
)
from control_plane.sandbox.guest_network import (
    POLICY_FILES as POLICY_FILES,
)
from control_plane.sandbox.guest_network import (
    SETUP as SETUP,
)
from control_plane.sandbox.guest_network import (
    add_model_routes as add_model_routes,
)
from control_plane.sandbox.guest_network import (
    closed_guest as closed_guest,
)
from control_plane.sandbox.guest_network import (
    ensure_loopback_name as ensure_loopback_name,
)
from control_plane.sandbox.guest_network import (
    guarded_network as guarded_network,
)
from control_plane.sandbox.guest_network import (
    model_ports as model_ports,
)
from control_plane.sandbox.guest_network import (
    network_policy as network_policy,
)
from control_plane.sandbox.guest_network import (
    package_safety_age as package_safety_age,
)
from control_plane.sandbox.guest_network import (
    rewrite_firewall as rewrite_firewall,
)
from control_plane.sandbox.guest_network import (
    save_network_access as save_network_access,
)
from control_plane.sandbox.health import check_hermes_model, check_hermes_route
from control_plane.sandbox.install_hermes import (
    hermes_config as hermes_config,
)
from control_plane.sandbox.install_hermes import (
    model_configuration as model_configuration,
)
from control_plane.sandbox.install_hermes import (
    read_model_key as read_model_key,
)
from control_plane.sandbox.install_hermes import (
    resume_model_key as resume_model_key,
)
from control_plane.sandbox.install_hermes import (
    team_profile_config as team_profile_config,
)
from control_plane.sandbox.install_inventory import (
    config as config,
)
from control_plane.sandbox.install_inventory import (
    play as play,
)
from control_plane.sandbox.install_inventory import (
    prepare_dispatch as prepare_dispatch,
)
from control_plane.sandbox.install_inventory import (
    prepare_files as prepare_files,
)
from control_plane.sandbox.install_inventory import (
    read_inventory as read_inventory,
)
from control_plane.sandbox.install_inventory import (
    save_inventory as save_inventory,
)
from control_plane.sandbox.release import ROOT as ROOT
from control_plane.sandbox.services import (
    STACK,
    Agent,
    activate_agent,
    owner_setup,
    stage_zulip_trust,
    wait,
)
from control_plane.sandbox.settings import atomic_json, atomic_text, read_private

HOME = Path(os.environ.get("CAMPO_GUEST_HOME", str(ROOT.parent)))
PRIVATE = HOME / "private"
# The host streams recipe output to the terminal without keeping it. A failed
# update's diagnostics read the failing task from this copy of the last run.
RECIPE_LOG = HOME / "logs" / "recipe.log"
STATE = HOME / "stack"
NETWORK = STACK
PROFILE = "campo-agent"
EMAIL = "owner@example.test"
MODEL_BRIDGE = "campo-model"
MODEL_KEY_ENV = models.KEY_ENV
OCCUPIED_DISK = "The selected disk already contains a Campo sandbox."
ORPHAN_DISK = (
    "This disk has an unfinished Campo setup that is not tied to this sandbox. "
    "Destroy the VM or run `sandbox recover`."
)
POLICY_NAMES = {actions.FILE, approvals.FILE, INTERNET_MARKER, OFFLINE_MARKER}


def run(*argv: str, capture: bool = False, data: str | None = None) -> str:
    return (
        subprocess.run(  # noqa: S603 -- fixed tool arguments in the Lima guest
            argv,
            cwd=ROOT,
            input=data,
            text=True,
            capture_output=capture,
            check=True,
            timeout=1800,
        ).stdout
        or ""
    )


def token(name: str) -> str:
    path = PRIVATE / name
    if (value := read_private(path)) is None:
        value = secrets.token_hex(24)
        atomic_text(path, value + "\n")
    return value


def prepare_guest(*, cached: bool = False) -> None:
    guarded_network()
    if not run(
        "docker",
        "network",
        "ls",
        "--filter",
        f"name=^{NETWORK}$",
        "--quiet",
        capture=True,
    ).strip():
        run("docker", "network", "create", "--internal", NETWORK)
    venv = HOME / "venv"
    os.environ["ANSIBLE_COLLECTIONS_PATH"] = str(HOME / "collections")
    if cached:
        return
    run("python3", "-m", "venv", str(venv))
    run(str(venv / "bin/pip"), "install", "--require-hashes", "-r", "requirements.lock")
    run(
        str(venv / "bin/ansible-galaxy"),
        "collection",
        "install",
        "-r",
        "requirements.yml",
    )


def require_guest() -> None:
    if Path("/etc/campo-sandbox").read_text().strip() != "lima":
        raise RuntimeError("Run the sandbox installer inside its Campo Lima VM.")


def prepared_image(*, required: bool) -> str | None:
    from control_plane.sandbox.cache import PREPARED, input_digest

    marker = PREPARED / "manifest.json"
    if not marker.is_file():
        if required:
            raise RuntimeError("The selected disk is missing prepared Campo inputs.")
        return None
    metadata = json.loads(marker.read_text())
    if metadata["inputs"] != input_digest(ROOT):
        raise RuntimeError(
            "The prepared guest does not match this checkout's pinned inputs."
        )
    return str(metadata["hermes_image"])


def require_empty_disk(*, prepared: bool, allow_policy_files: bool = False) -> None:
    # A blank instance-id retries a crashed write; installed, state/private, and
    # docker ps/volume checks still block takeover (test all four before editing).
    marker, installed = HOME / "instance-id", PRIVATE / "installed"
    if (
        marker.is_symlink()
        or (marker.exists() and (not marker.is_file() or read_private(marker)))
        or installed.exists()
        or installed.is_symlink()
    ):
        raise RuntimeError(OCCUPIED_DISK)
    if STATE.exists() or STATE.is_symlink() or PRIVATE.is_symlink():
        raise RuntimeError(ORPHAN_DISK)
    if PRIVATE.exists() and not (allow_policy_files and policy_only()):
        raise RuntimeError(ORPHAN_DISK)
    if (prepared or PRIVATE.exists() or marker.exists()) and (
        run("docker", "ps", "-aq", capture=True).strip()
        or run("docker", "volume", "ls", "-q", capture=True).strip()
    ):
        if PRIVATE.exists() or marker.exists():
            raise RuntimeError(ORPHAN_DISK)
        raise RuntimeError(
            "A prepared disk must have no containers or service volumes."
        )


def policy_only() -> bool:
    return PRIVATE.is_dir() and all(
        path.name in POLICY_NAMES and not path.is_symlink() and path.is_file()
        for path in PRIVATE.iterdir()
    )


def admit_instance(
    instance_id: str, *, prepared: bool, allow_policy_files: bool = False
) -> None:
    if not instance_id.strip():
        raise RuntimeError("The sandbox install request has no instance ID.")
    marker = HOME / "instance-id"
    owner = (
        read_private(marker) if not marker.is_symlink() and marker.is_file() else None
    )
    if owner is not None:
        if owner != instance_id or PRIVATE.is_symlink():
            raise RuntimeError(OCCUPIED_DISK)
        return
    require_empty_disk(prepared=prepared, allow_policy_files=allow_policy_files)
    atomic_text(marker, instance_id + "\n")


def admit(request: dict[str, Any]) -> str | None:
    require_guest()
    image = prepared_image(required=request["prepared"])
    # The host records the install and its target ID before sending this request.
    admit_instance(
        request["instance_id"], prepared=image is not None, allow_policy_files=True
    )
    PRIVATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    PRIVATE.chmod(0o700)
    return image


def require_installed() -> None:
    if not (PRIVATE / "installed").is_file():
        raise RuntimeError("Setup is incomplete. Retry sandbox apply to finish.")


def stage_prepared_sources(inventory: dict[str, Any]) -> None:
    from control_plane.sandbox.cache import PREPARED

    for name in ("paperclip", "zulip"):
        root = STATE / name
        root.mkdir(parents=True, exist_ok=True)
        (root / ".stack-owner").write_text(inventory["stack_id"] + "\n")
        if not (root / "upstream").exists():
            shutil.copytree(PREPARED / name, root / "upstream", symlinks=True)
        inventory["stack_components"][name]["offline"] = True


def verify_installed_model(model: dict[str, Any] | None, key: str | None) -> None:
    if model is not None:
        routes, keys = saved_model_routes()
        selected = routes.get("lead", model)
        selected_key = keys["lead"] if "lead" in keys else resume_model_key(key)
        if "endpoint" in selected or selected.get("transport") == models.CLAUDE:
            check_hermes_route(PROFILE, selected, selected_key)
        else:
            check_hermes_model(
                PROFILE, selected["name"], selected["port"], selected_key
            )


def main(
    ports: dict[str, int],
    model: dict[str, Any] | None = None,
    api_key: str | None = None,
    deployment: dict[str, Any] | None = None,
    *,
    image: str | None,
) -> None:
    os.umask(0o077)
    if (PRIVATE / "installed").is_file():
        verify_installed_model(model, api_key)
        return
    if model is not None:
        if api_key is not None:
            atomic_text(PRIVATE / "model-key", api_key + "\n")
        atomic_json(PRIVATE / "model.json", model)
    deployment = deployment or {}
    package_config = deployment.get("packages")
    if model is not None and "agent_models" in deployment:
        save_model_routes(model, deployment)
    prepare_files()
    packages.configure(PRIVATE, package_config)
    inventory = config(
        ports,
        deployment.get("browser_urls"),
        external_vault=deployment.get("external_vault", False),
        files=vault.file_kinds(deployment),
    )
    native = {
        name: values["endpoint"]
        for name, values in inventory["stack_components"].items()
    }
    ensure_loopback_name(
        inventory["stack_components"]["zulip"]["hostname"].partition(":")[0]
    )
    if image is not None:
        stage_prepared_sources(inventory)
    prepare_guest(cached=image is not None)
    from control_plane.sandbox import cache

    specs, _ = cache.manifests()
    inventory["stack_components"]["paperclip"]["runtime_image"] = (
        cache.paperclip_runtime(specs["paperclip"], cached=image is not None)
    )
    inventory["stack_components"]["paperclip"]["stage_task_helper"] = model is not None
    prepare_dispatch(with_agent=model is not None)
    if model is not None:
        inventory["stack_components"]["forgejo"]["gateway_network"] = NETWORK
        managed = cache.managed_hermes(cached=image is not None)
        stage_paperclip_cli(
            inventory["stack_components"]["paperclip"]["runtime_image"],
            cached=image is not None,
        )
        prepare_team(
            managed,
            model,
            api_key,
            deployment.get("organization"),
            mounts=vault.worker_paths(STATE, inventory),
        )
    if model is None:
        inventory["stack_components"]["paperclip"].pop("ca_bundle_file")
    play(inventory)
    configured = owner_setup(
        native, PRIVATE, EMAIL, token, with_agent=model is not None
    )
    if model is not None and configured is not None:
        # Owner setup exports the sandbox's Zulip certificate.
        packages.configure(PRIVATE, package_config)
        start_hermes(inventory, ports["paperclip"], configured, model, image)
    if packages.saved(PRIVATE) or (PRIVATE / INTERNET_MARKER).exists():
        rewrite_firewall(PRIVATE)
    (PRIVATE / "installed").touch()


def stage_paperclip_cli(image: str, *, cached: bool) -> None:
    from control_plane.sandbox.cache import PREPARED

    cli = PREPARED / paperclip_cli.NAME
    if not cached:
        paperclip_cli.build(image, cli)
    paperclip_cli.stage(cli, PRIVATE)


def prepare_team(
    image: str,
    model: dict[str, Any],
    key: str | None,
    seed: dict[str, Any] | None = None,
    *,
    mounts: object = None,
) -> None:
    file = PRIVATE / "paperclip.compose.json"
    overlay = json.loads(file.read_text())
    stage_zulip_trust(PRIVATE)
    addition = team.compose(
        ROOT,
        PRIVATE,
        image,
        STATE / "paperclip/task-helper",
        mounts=mounts,
    )
    server = overlay["services"]["server"]
    server["environment"].update(addition["services"]["server"].pop("environment"))
    server.update(addition["services"].pop("server"))
    dispatch = overlay["services"]["hermes-dispatch"]
    dispatch.pop("networks")
    dispatch["network_mode"] = "service:server"
    overlay["services"].update(addition.pop("services"))
    overlay.update(addition)
    file.write_text(json.dumps(overlay))
    packages.update_overlay(file, team.workers(PRIVATE), PRIVATE)
    capacity.enable(ROOT, PRIVATE, STATE)
    save_team_model_key(key, model)
    if seed is not None:
        organization.save(PRIVATE / "team", seed)


def save_model_routes(model: dict[str, Any], request: dict[str, Any]) -> None:
    assigned = {"default": model, **request.get("agent_models", {})}
    catalog = request.get("catalog", {})
    catalog_keys = {
        alias: models.catalog_route_key(alias, assigned) for alias in catalog
    }
    atomic_json(
        PRIVATE / "model-routes.json",
        assigned | {key: catalog[alias] for alias, key in catalog_keys.items()},
    )
    atomic_json(
        PRIVATE / "model-route-names.json",
        {"catalog": catalog_keys, "assignments": list(assigned)},
    )
    atomic_json(PRIVATE / "model-keys.json", request.get("model_keys", {}))


def saved_model_routes() -> tuple[dict[str, Any], dict[str, Any]]:
    routes, keys = PRIVATE / "model-routes.json", PRIVATE / "model-keys.json"
    return (
        json.loads(routes.read_text()) if routes.is_file() else {},
        json.loads(keys.read_text()) if keys.is_file() else {},
    )


def save_team_model_key(key: str | None, model: dict[str, Any]) -> None:
    environment = PRIVATE / "team/model.env"
    name = models.key_env(model, MODEL_KEY_ENV)
    atomic_text(environment, f"{name}={key}\n" if key else "")


def start_hermes(
    inventory: dict[str, Any],
    paperclip_port: int,
    configured: Agent,
    model: dict[str, Any],
    image: str | None,
) -> None:
    api_key = read_model_key()
    policy = team_profile_config(model, api_key)
    projects = configured.paperclip.call(
        f"/api/companies/{configured.company}/projects"
    )
    project = next(item["id"] for item in projects if item["name"] == "Sandbox")
    team.configure(
        PRIVATE / "team", configured.company, project, paperclip_port, policy
    )
    hermes_config(inventory, paperclip_port, configured, model, api_key)
    if image is not None:
        inventory["stack_components"]["hermes"]["runtime_image"] = image
    play(inventory)
    if "endpoint" in model or model.get("transport") == models.CLAUDE:
        check_hermes_route(PROFILE, model, api_key)
    else:
        check_hermes_model(PROFILE, model["name"], model["port"], api_key)
    gateway_state = (
        STATE / f"hermes/roles/{PROFILE}/profiles/{PROFILE}/gateway_state.json"
    )
    wait(
        "Hermes Zulip attachment",
        lambda: (
            json.loads(gateway_state.read_text()) if gateway_state.is_file() else {}
        ),
        lambda state: (
            state.get("platforms", {}).get("zulip", {}).get("state") == "connected"
        ),
    )
    activate_agent(configured)


if __name__ == "__main__":
    if sys.argv[1] == "--status":
        if not (PRIVATE / "installed").exists():
            print("Setup is incomplete. Retry sandbox apply to finish.")
        print(
            run(
                "docker", "ps", "--format", "{{.Names}}: {{.Status}}", capture=True
            ).strip()
        )
    else:
        # The endpoint credential travels over stdin only, never guest argv.
        model_credentials = json.loads(sys.stdin.read() or "{}")
        os.umask(0o077)
        require_guest()
        require_installed()
        verify_installed_model(
            json.loads(sys.argv[2]), model_credentials.get("api_key")
        )
