"""Prepare the sandbox's inventory and run the existing Campo playbooks in its VM."""

import json
import os
import secrets
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from control_plane.sandbox import (
    actions,
    approvals,
    capacity,
    compute,
    experiments,
    guest_network,
    install_collections,
    install_hermes,
    install_inventory,
    install_progress,
    install_time,
    models,
    organization,
    packages,
    paperclip_cli,
    team,
    vault,
    worker_limits,
)
from control_plane.sandbox.health import check_hermes_model, check_hermes_route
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

INTERNET = guest_network.INTERNET
INTERNET_MARKER = guest_network.INTERNET_MARKER
OFFLINE = guest_network.OFFLINE
OFFLINE_MARKER = guest_network.OFFLINE_MARKER
POLICY_FILES = guest_network.POLICY_FILES
SETUP = guest_network.SETUP
add_model_routes = guest_network.add_model_routes
ensure_loopback_name = guest_network.ensure_loopback_name
guarded_network = guest_network.guarded_network
model_ports = guest_network.model_ports
network_policy = guest_network.network_policy
package_safety_age = guest_network.package_safety_age
rewrite_firewall = guest_network.rewrite_firewall
save_network_access = guest_network.save_network_access

hermes_config = install_hermes.hermes_config
model_configuration = install_hermes.model_configuration
read_model_key = install_hermes.read_model_key
resume_model_key = install_hermes.resume_model_key
team_profile_config = install_hermes.team_profile_config

config = install_inventory.config
play = install_inventory.play
prepare_dispatch = install_inventory.prepare_dispatch
prepare_files = install_inventory.prepare_files
read_inventory = install_inventory.read_inventory
save_inventory = install_inventory.save_inventory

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


def run(
    *argv: str, capture: bool = False, data: str | None = None, cwd: Path | None = None
) -> str:
    return (
        subprocess.run(  # noqa: S603 -- fixed tool arguments in the Lima guest
            argv,
            cwd=cwd or ROOT,
            input=data,
            text=True,
            capture_output=capture,
            check=True,
            timeout=install_time.current().total,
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
    install_collections.install_collections(str(venv / "bin/ansible-galaxy"))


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
    if not (PRIVATE / "installed").is_file():
        with install_progress.installing(PRIVATE):
            if not (PRIVATE / "installed").is_file():
                first_install(ports, model, api_key, deployment or {}, image)
                return
    if network_policy(PRIVATE) in (guest_network.SPLIT, INTERNET):
        rewrite_firewall(PRIVATE)
    verify_installed_model(model, api_key)


STEPS = install_progress.STEPS


@contextmanager
def step(name: str, detail: str) -> Iterator[None]:
    with install_progress.record_step(PRIVATE, name, detail):
        yield


def first_install(
    ports: dict[str, int],
    model: dict[str, Any] | None,
    api_key: str | None,
    deployment: dict[str, Any],
    image: str | None,
) -> None:
    from control_plane.sandbox import cache

    with step("prepare", "Preparing sandbox configuration"):
        if model is not None:
            if api_key is not None:
                atomic_text(PRIVATE / "model-key", api_key + "\n")
            atomic_json(PRIVATE / "model.json", model)
        if model is not None and "agent_models" in deployment:
            save_model_routes(model, deployment)
        prepare_files()
        packages.configure(PRIVATE, deployment.get("packages"))
        inventory = config(
            ports,
            deployment.get("browser_urls"),
            external_vault=deployment.get("external_vault", False),
            files=vault.file_kinds(deployment),
        )
        vault.set_staging_inventory(inventory, deployment)
        native = install_inventory.endpoints(inventory)
        ensure_loopback_name(
            inventory["stack_components"]["zulip"]["hostname"].partition(":")[0]
        )
    with step("guest-tools", "Preparing guest tools and networking"):
        if image is not None:
            stage_prepared_sources(inventory)
        prepare_guest(cached=image is not None)
    with step("runtime-images", "Preparing runtime images and worker tools"):
        inventory["stack_components"]["paperclip"]["runtime_image"] = (
            cache.prepare_paperclip(
                PRIVATE,
                prepared=image is not None,
                source=deployment.get("image_source", "auto"),
            )
        )
        inventory["stack_components"]["paperclip"]["stage_task_helper"] = (
            model is not None
        )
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
            worker_limits.reconcile(PRIVATE, deployment)
            compute.render_for_install(ROOT, PRIVATE, STATE, inventory, deployment)
            experiments.render_for_install(PRIVATE, deployment)
    with step("services", "Starting Paperclip, Forgejo and Zulip"):
        if model is None:
            inventory["stack_components"]["paperclip"].pop("ca_bundle_file")
        play(inventory)
    with step("owner", "Setting up the sandbox owner"):
        configured = owner_setup(
            native, PRIVATE, EMAIL, token, with_agent=model is not None
        )
    if model is not None and configured is not None:
        with step("hermes", "Starting Hermes"):
            # Owner setup exports the sandbox's Zulip certificate.
            packages.configure(PRIVATE, deployment.get("packages"))
            cache.verify_prepared_hermes(image)
            start_hermes(inventory, ports["paperclip"], configured, model, image)
    with step("finish", "Finalizing guest setup"):
        # Every final policy closes the VM itself, even when agents get internet access.
        # Write it last: without a prepared disk, the Hermes step still downloads.
        if packages.saved(PRIVATE) or network_policy(PRIVATE) in (
            guest_network.SPLIT,
            INTERNET,
        ):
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
    from control_plane.sandbox import zone_placement

    addition = team.compose(
        ROOT,
        PRIVATE,
        image,
        STATE / "paperclip/task-helper",
        mounts=mounts,
        zones=zone_placement.zones(PRIVATE / "team"),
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
        lambda: json.loads(
            gateway_state.read_text() if gateway_state.is_file() else "{}"
        ),
        lambda state: (
            state.get("platforms", {}).get("zulip", {}).get("state") == "connected"
        ),
        timeout=install_time.current().hermes,
    )
    activate_agent(configured)


def cli() -> None:
    if sys.argv[1] == "--status":
        install_progress.guest_status(PRIVATE, run)
    else:
        # The endpoint credential travels over stdin only, never guest argv.
        creds = json.loads(sys.stdin.read() or "{}")
        os.umask(0o077)
        require_guest()
        require_installed()
        verify_installed_model(json.loads(sys.argv[2]), creds.get("api_key"))


if __name__ == "__main__":
    cli()
