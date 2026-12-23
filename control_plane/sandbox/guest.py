"""Run a sandbox operation inside its own Lima guest."""

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from control_plane.sandbox import (
    access_check,
    actions,
    approvals,
    board,
    bundle,
    cache,
    compute,
    dashboard_lease,
    delivery,
    experiments,
    file_checks,
    forge,
    guest_network,
    install,
    lead_access,
    managed_models,
    models,
    organization,
    paperclip_cli,
    repository_access,
    settings,
    team,
    tool_delivery,
    vault,
    worker_limits,
    worker_parking,
)
from control_plane.sandbox.bundle import tools_for as tools_for
from control_plane.sandbox.dashboard_lease import apply_slot_settings
from control_plane.sandbox.health import (
    check_hermes_model,
    check_hermes_route,
    require_idle,
)
from control_plane.sandbox.services import FORGEJO_HEALTH_PATH, Api


def inventory() -> dict[str, Any]:
    host = install.read_inventory(install.PRIVATE / "inventory.json")
    forgejo = host["stack_components"].get("forgejo")
    if forgejo and forgejo.get("health_url") == forgejo["endpoint"] + "/api/v1/version":
        forgejo["health_url"] = forgejo["endpoint"] + FORGEJO_HEALTH_PATH
    return host


def apply_model(
    vars_: dict[str, Any], tool_root: Path, model: dict[str, Any], key: str | None
) -> None:
    path = (
        install.STATE
        / f"hermes/roles/{install.PROFILE}/profiles/{install.PROFILE}/config.yaml"
    )
    current = install.run(
        str(tool_root / "venv/bin/python"),
        "-c",
        "import json,sys,yaml; print(json.dumps(yaml.safe_load(open(sys.argv[1]))))",
        str(path),
        capture=True,
    )
    role = vars_["stack_components"]["hermes"]["roles"][0]
    role["configuration"] = install.model_configuration(json.loads(current), model, key)
    role["config_generation"] = uuid4().hex
    env = install.PRIVATE / "hermes.env"
    names = (install.MODEL_KEY_ENV, models.OAUTH_TOKEN_ENV)
    lines = [
        line
        for line in env.read_text().splitlines()
        if not line.startswith(tuple(f"{name}=" for name in names))
    ]
    if key is not None:
        lines.append(f"{models.key_env(model, install.MODEL_KEY_ENV)}={key}")
    settings.atomic_text(env, "\n".join(lines) + "\n")


def verify(
    vars_: dict[str, Any], request: dict[str, Any], *, source: Path = install.ROOT
) -> None:
    install.play(
        vars_,
        "verify",
        root=source,
        tools=tools_for(source),
        inventory=install.PRIVATE / "verify.json",
    )
    verify_model(request.get("model"))


def verify_model(default: dict[str, Any] | None) -> None:
    if default:
        routes, keys = install.saved_model_routes()
        if "lead" in routes:
            check_hermes_route(install.PROFILE, routes["lead"], keys.get("lead"))
        elif default.get("endpoint") or default.get("transport") == models.CLAUDE:
            check_hermes_route(install.PROFILE, default, install.resume_model_key(None))
        else:
            check_hermes_model(
                install.PROFILE,
                default["name"],
                default["port"],
                install.resume_model_key(None),
            )


def change_team_model(model: dict[str, Any], key: str | None) -> bool:
    directory = install.PRIVATE / "team"
    policy = directory / team.POLICY
    if not policy.is_file():
        return False
    current = json.loads((install.PRIVATE / "model.json").read_text())
    if current == model and install.read_model_key() == key:
        return False
    managed = json.loads(policy.read_text())
    managed["profileConfig"] = install.team_profile_config(model, key)
    settings.atomic_json(policy, managed)
    install.save_team_model_key(key, model)
    return True


def model_request(request: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    model = request["model"]
    key = request.get("api_key")
    settings.atomic_json(install.PRIVATE / "model.json", model)
    install.save_model_routes(model, request)
    if key is not None:
        settings.atomic_text(install.PRIVATE / "model-key", key + "\n")
    else:
        (install.PRIVATE / "model-key").unlink(missing_ok=True)
    selected = request.get("agent_models", {})
    return (
        selected.get("lead", model),
        request.get("model_keys", {}).get("lead") if "lead" in selected else key,
    )


def lead_changed(request: dict[str, Any]) -> bool:
    routes, keys = install.saved_model_routes()
    selected = request.get("agent_models", {})
    previous = routes.get("lead") or managed_models.read(install.PRIVATE / "model.json")
    previous_key = keys["lead"] if "lead" in keys else install.read_model_key()
    return (previous, previous_key) != (
        selected.get("lead", request["model"]),
        request.get("model_keys", {}).get("lead")
        if "lead" in selected
        else request.get("api_key"),
    )


def configure_models(
    vars_: dict[str, Any],
    tools: Path,
    request: dict[str, Any],
    *,
    packages_changed: bool,
) -> None:
    directory = install.PRIVATE / "team"
    policy = managed_models.read(directory / team.POLICY)
    api = team.paperclip_owner(directory, policy) if policy else None
    if api is not None:
        managed_models.require_idle(api, policy["companyId"])
    key = request.get("api_key")
    # Keep an interruption visible and retry changes to inheriting profiles on resume of apply.
    updating = directory / "model-update-pending"
    key_changed = install.read_model_key() != key
    changed = change_team_model(request["model"], key)
    if api and changed:
        updating.touch(mode=0o600)
    lead_pending = install.PRIVATE / "lead-model-pending"
    if lead_changed(request) or lead_pending.is_file():
        lead_pending.touch(mode=0o600)
    selected, selected_key = model_request(request)
    install.rewrite_firewall(install.PRIVATE)
    if lead_pending.is_file():
        apply_model(vars_, tools, selected, selected_key)
    if key_changed or packages_changed or updating.is_file():
        apply_slot_settings(inventory(), tools)
    if api is not None:
        managed_models.reconcile(
            directory, policy, api, default_changed=updating.is_file()
        )
        updating.unlink(missing_ok=True)
        approvals.apply_team(directory, policy, api, approvals.mode(install.PRIVATE))


def reconcile_managed_models() -> None:
    """Reconcile managed profiles without changing any saved model file.

    The unchanged-models check in `model_only` compares only saved local
    files, so it cannot see a Paperclip `campoModel` change. The early
    return therefore still reconciles: `apply_agent` is digest-idempotent,
    so agents whose route is already applied are no-ops, and idle is
    required only when a route digest actually differs.
    """
    directory = install.PRIVATE / "team"
    policy = managed_models.read(directory / team.POLICY)
    if not policy:
        return
    api = team.paperclip_owner(directory, policy)
    # No unconditional idle check here: an unchanged apply (e.g. only
    # forge_access or actions changed) must succeed during a live run.
    # reconcile() requires idle only before the first profile whose route
    # digest actually differs from managed-models.json.
    managed_models.reconcile(
        directory, policy, api, default_changed=False, require_idle_when_needed=True
    )


def model_only(request: dict[str, Any]) -> None:
    vars_ = inventory()
    compute.stop_disabled(install.PRIVATE, install.STATE, request)
    packages_changed = configure_packages(request)
    packages_changed |= worker_limits.reconcile(install.PRIVATE, request, retry=True)
    compute.reconcile(install.ROOT, install.PRIVATE, install.STATE, vars_, request)
    exp_pending = experiments.apply_and_provision(
        install.PRIVATE, install.STATE, request
    )
    packages_changed |= compute.pending(install.PRIVATE).exists() or exp_pending
    hermes = vars_["stack_components"]["hermes"]
    approvals_changed = hermes.get("approvals") != approvals.mode(install.PRIVATE)
    hermes["approvals"] = approvals.mode(install.PRIVATE)
    model = request["model"]
    key = request.get("api_key")
    verified = install.PRIVATE / "verified-model.json"
    routes, keys = install.saved_model_routes()
    requested = {
        "default": model,
        **request.get("catalog", {}),
        **request.get("agent_models", {}),
    }
    if (
        not packages_changed
        and not approvals_changed
        and verified.is_file()
        and json.loads(verified.read_text()) == model
        and install.read_model_key() == key
        and (routes or {"default": model}) == requested
        and keys == request.get("model_keys", {})
        and not (install.PRIVATE / "team/model-update-pending").is_file()
    ):
        reconcile_managed_models()
        verify(vars_, request)
        return
    verified.unlink(missing_ok=True)
    scoped = vars_ | {
        "stack_components": {"hermes": vars_["stack_components"]["hermes"]},
        "stack_sensitive": {"hermes": vars_["stack_sensitive"]["hermes"]},
    }
    tools = tools_for(install.ROOT)
    configure_models(
        scoped, tools, request, packages_changed=packages_changed or approvals_changed
    )
    compute.pending(install.PRIVATE).unlink(missing_ok=True)
    (install.PRIVATE / worker_limits.PENDING).unlink(missing_ok=True)
    experiments.finish_apply(install.PRIVATE)
    install.play(
        scoped, tools=tools, inventory=install.PRIVATE / "model-inventory.json"
    )
    # Ansible rewrites the lead .env, dropping the Forgejo token.
    lead_access.re_enroll(
        install.PRIVATE, vars_["stack_components"].get("forgejo", {}).get("endpoint")
    )
    verify(vars_, request)
    install.save_inventory(vars_, install.PRIVATE / "inventory.json")
    (install.PRIVATE / "lead-model-pending").unlink(missing_ok=True)
    settings.atomic_json(verified, model)


def vault_only(request: dict[str, Any]) -> None:
    vars_ = inventory()
    compute.stop_disabled(install.PRIVATE, install.STATE, request)
    worker_limits.reconcile(install.PRIVATE, request)
    vault.set_requested_inventory(vars_, request)
    components, sensitive = {}, {}
    if request["model"]:
        components["hermes"] = vars_["stack_components"]["hermes"]
        sensitive["hermes"] = vars_["stack_sensitive"]["hermes"]
        vault.update_workers(
            install.PRIVATE / "paperclip.compose.json",
            team.workers(install.PRIVATE),
            vault.worker_paths(install.STATE, vars_),
            research_vault=vault.research_vault(request),
        )
    compute.reconcile(install.ROOT, install.PRIVATE, install.STATE, vars_, request)
    experiments.apply_and_provision(install.PRIVATE, install.STATE, request)
    tools = tools_for(install.ROOT)
    install.play(
        vars_ | {"stack_components": components, "stack_sensitive": sensitive},
        tools=tools,
        inventory=install.PRIVATE / "vault-inventory.json",
    )
    if request["model"]:
        apply_slot_settings(vars_, tools)
        compute.pending(install.PRIVATE).unlink(missing_ok=True)
        experiments.finish_apply(install.PRIVATE)
        # Re-enroll here: model_only returns early when models are unchanged.
        lead_access.re_enroll(
            install.PRIVATE,
            vars_["stack_components"].get("forgejo", {}).get("endpoint"),
        )
    install.save_inventory(vars_, install.PRIVATE / "inventory.json")
    if request["model"]:
        model_only(request)
    else:
        configure_packages(request)
        verify(vars_, request)


def stage_upgrade(request: dict[str, Any]) -> None:  # noqa: PLR0915 -- ordered upgrade steps
    tools = install.ROOT.parent / "inputs"
    metadata = json.loads((tools / "manifest.json").read_text())
    _, proxy = cache.manifests(tools / "venv/bin/python")
    model = request.get("model")
    vars_ = inventory()
    compute.stop_disabled(install.PRIVATE, install.STATE, request)
    vault.set_requested_inventory(vars_, request)
    vars_["stack_local_images"] = {ref: bundle.alias(ref) for ref in metadata["images"]}
    vars_["ansible_python_interpreter"] = str(tools / "venv/bin/python")
    components = vars_["stack_components"]
    components["paperclip"]["runtime_image"] = metadata["paperclip_image"]
    # Deploy waits in inventory order. Let Zulip finish before Paperclip restarts workers.
    vars_["stack_components"] = {"zulip": components["zulip"], **components}
    for name in ("paperclip", "zulip"):
        live = install.STATE / name / "upstream"
        if live.is_symlink():
            live.unlink()
        else:
            shutil.rmtree(live)
        live.symlink_to(tools / name, target_is_directory=True)
        vars_["stack_components"][name]["offline"] = True
    vars_["stack_components"]["forgejo"]["offline"] = True
    # The request carries the selected model even when its settings are unchanged.
    if model:
        vars_["stack_components"]["paperclip"]["stage_task_helper"] = True
        paperclip_cli.stage(tools / paperclip_cli.NAME, install.PRIVATE)
        changed = change_team_model(model, request.get("api_key"))
        selected, selected_key = model_request(request)
        apply_model(vars_, tools, selected, selected_key)
        role = vars_["stack_components"]["hermes"]["roles"][0]
        paperclip_cli.register_skill(role["configuration"])
        vars_["stack_components"]["hermes"].update(
            runtime_image=metadata["hermes_image"],
            offline=True,
            approvals=approvals.mode(install.PRIVATE),
        )
        overlay = install.PRIVATE / "hermes.compose.json"
        data = json.loads(overlay.read_text())
        data["services"][install.PROFILE]["volumes"] = [
            f"{install.ROOT}/components/agent-runtime/hermes/hire/report.py:/opt/native-hire/report.py:ro",
            f"{install.STATE}/paperclip/task-helper:/opt/native-hire/task-helper:ro",
            f"{install.ROOT}/components/agent-runtime/hermes/hire/campo_tool.py:/usr/local/bin/campo-tool:ro",
            *paperclip_cli.mounts(install.PRIVATE),
        ]
        settings.atomic_json(overlay, data)
    install.prepare_dispatch(with_agent=model is not None, proxy=bundle.alias(proxy))
    if model and (install.PRIVATE / "team").is_dir():
        install.prepare_team(
            metadata["managed_hermes_image"],
            model,
            request.get("api_key"),
            mounts=vault.worker_paths(install.STATE, vars_),
        )
    configure_packages(request)
    worker_limits.reconcile(install.PRIVATE, request)
    compute.reconcile(install.ROOT, install.PRIVATE, install.STATE, vars_, request)
    experiments.apply_and_provision(install.PRIVATE, install.STATE, request)
    with dashboard_lease.maintenance(install.PRIVATE, install.STATE):
        install.play(
            vars_,
            "deploy",
            tools=tools,
            inventory=install.PRIVATE / "upgrade.json",
        )
    compute.pending(install.PRIVATE).unlink(missing_ok=True)
    experiments.finish_apply(install.PRIVATE)
    if model:
        forge_endpoint = vars_["stack_components"]["forgejo"]["endpoint"]
        owner = finish_team_upgrade(forge_endpoint, changed)
        # Deploy rewrites the lead's private environment even if the model is unchanged.
        lead_access.re_enroll(install.PRIVATE, forge_endpoint, owner=owner)
    verify(vars_, request)
    install.save_inventory(vars_, install.PRIVATE / "inventory.json")
    if receipts := metadata.get("image_receipts"):
        cache.save_image_receipt(install.PRIVATE, receipts)
    else:
        (install.PRIVATE / cache.IMAGE_RECEIPT).unlink(missing_ok=True)
    if model:
        settings.atomic_json(install.PRIVATE / "verified-model.json", model)


def finish_team_upgrade(forge_endpoint: str, default_changed: bool) -> Api | None:
    directory = install.PRIVATE / "team"
    policy = managed_models.read(directory / team.POLICY)
    if not policy:
        return None
    paperclip_cli.register_skill(policy["profileConfig"])
    settings.atomic_json(directory / team.POLICY, policy)
    install.rewrite_firewall(install.PRIVATE)
    api = team.paperclip_owner(directory, policy)
    managed_models.reconcile(directory, policy, api, default_changed=default_changed)
    approvals.apply_team(directory, policy, api, approvals.mode(install.PRIVATE))
    for repository in sorted(repository_access.aliases(directory)):
        forge_port = urlsplit(forge_endpoint).port
        if forge_port is None:
            raise RuntimeError("The sandbox Forgejo endpoint has no port.")
        server = forge.local_forge(forge_port)
        organization.protect(
            server,
            repository,
            preserve=actions.opted_in(install.PRIVATE, repository),
            merger=organization.merger_login(install.PRIVATE),
        )
    return api


configure_packages = guest_network.configure_packages


def install_sandbox(request: dict[str, Any], image: str | None) -> None:
    install.main(
        request["ports"],
        request.get("model"),
        request.get("api_key"),
        request,
        image=image,
    )
    experiments.ensure_worker_users(install.PRIVATE)
    verify(inventory(), request)
    if request.get("model"):
        settings.atomic_json(install.PRIVATE / "verified-model.json", request["model"])


def save_policies(request: dict[str, Any]) -> None:
    install.save_network_access(request)
    worker_parking.prepare(install.PRIVATE, install.STATE, request)
    if "agent_approvals" in request:
        approvals.save(install.PRIVATE, request["agent_approvals"])
    if "actions" in request:
        actions.save(install.PRIVATE, request["actions"])


def main(mode: str, request: dict[str, Any]) -> None:
    os.umask(0o077)
    if mode != "install":
        install.require_guest()
    file_checks.require_guest_mounts(mode, request)
    match mode:
        case "install" | "upgrade" | "model" | "vault":
            image = None
            if mode == "install":
                image = install.admit(request)
            else:
                install.require_installed()
            save_policies(request)
            apply_sandbox(mode, request, image=image)
            worker_parking.finish(install.PRIVATE, request)
        case "resume":
            verify_model(request.get("model"))
        case "packages":
            with team.deployment_lock(install.PRIVATE):
                configure_packages(request)
            tool_delivery.reconcile(install.PRIVATE, request)
        case "reuse-inputs":
            previous = Path(request["previous_source"]).parent / "inputs"
            if bundle.reuse(install.ROOT.parent, previous):
                print("ready")
        case "idle":
            require_idle(
                request["ports"]["paperclip"],
                install.EMAIL,
                install.PRIVATE / "paperclip-password",
            )
        case "preflight":
            bundle.admit(install.ROOT.parent)
        case _:
            raise RuntimeError("Unknown guest operation.")


def apply_sandbox(
    mode: str, request: dict[str, Any], *, image: str | None = None
) -> None:
    directory = install.PRIVATE / "team"
    access = request.get("forge_access")
    repository_access.validate_aliases(access, repository_access.aliases(directory))
    if mode == "install":
        install_sandbox(request, image)
    else:
        with team.deployment_lock(install.PRIVATE):
            {"upgrade": stage_upgrade, "model": model_only, "vault": vault_only}[mode](
                request
            )
    if (directory / team.POLICY).is_file() and (
        access is not None or repository_access.aliases(directory)
    ):
        with team.deployment_lock(install.PRIVATE):
            server = forge.local_forge(request["ports"]["forgejo"])
            repository_access.configure(directory, server, access)
            repository_access.refresh(directory, server)
        access_check.apply(install.PRIVATE, request["ports"]["forgejo"])
    current = inventory()
    if request.get("board") or (install.PRIVATE / board.ENABLED).is_file():
        board.apply(
            request.get("board", False),
            current,
            tools_for(install.ROOT),
            request["ports"]["forgejo"],
        )
    tool_delivery.reconcile(install.PRIVATE, request)
    delivery.apply_guest(request, install.PRIVATE, current)


if __name__ == "__main__":
    main(sys.argv[1], json.load(sys.stdin))
