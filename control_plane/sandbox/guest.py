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
    actions,
    approvals,
    board,
    bundle,
    cache,
    delivery,
    file_checks,
    forge,
    install,
    lead_access,
    managed_models,
    models,
    organization,
    packages,
    paperclip_cli,
    repository_access,
    settings,
    team,
    vault,
)
from control_plane.sandbox.health import check_hermes_model, check_hermes_route
from control_plane.sandbox.services import FORGEJO_HEALTH_PATH, Api, wait_for_http


def inventory() -> dict[str, Any]:
    host = install.read_inventory(install.PRIVATE / "inventory.json")
    forgejo = host["stack_components"].get("forgejo")
    if forgejo and forgejo.get("health_url") == forgejo["endpoint"] + "/api/v1/version":
        forgejo["health_url"] = forgejo["endpoint"] + FORGEJO_HEALTH_PATH
    return host


def tools_for(source: Path) -> Path:
    staged = source.parent / "inputs"
    return staged if (staged / "venv/bin/ansible-playbook").is_file() else install.HOME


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
    write_private(env, "\n".join(lines) + "\n")


def write_private(path: Path, text: str) -> None:
    new = path.with_suffix(path.suffix + ".tmp")
    new.write_text(text)
    new.chmod(0o600)
    new.replace(path)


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
        write_private(install.PRIVATE / "model-key", key + "\n")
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


def apply_slot_settings(vars_: dict[str, Any], tools: Path) -> None:
    services = [
        f"slot-{uid}{suffix}"
        for uid, _, _ in team.slots(install.PRIVATE)
        for suffix in ("", "-dashboard")
    ]
    if services:
        scoped = vars_ | {
            "stack_components": {"paperclip": vars_["stack_components"]["paperclip"]},
            "stack_sensitive": {"paperclip": vars_["stack_sensitive"]["paperclip"]},
            "stack_apply_services": services,
        }
        install.play(
            scoped, tools=tools, inventory=install.PRIVATE / "team-inventory.json"
        )


def model_only(request: dict[str, Any]) -> None:
    vars_ = inventory()
    packages_changed = configure_packages(request)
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
        verify(vars_, request)
        return
    verified.unlink(missing_ok=True)
    scoped = vars_ | {
        "stack_components": {"hermes": vars_["stack_components"]["hermes"]},
        "stack_sensitive": {"hermes": vars_["stack_sensitive"]["hermes"]},
    }
    tools = tools_for(install.ROOT)
    configure_models(scoped, tools, request, packages_changed=packages_changed)
    install.play(
        scoped, tools=tools, inventory=install.PRIVATE / "model-inventory.json"
    )
    # Ansible's hermes role rewrites the standing lead's .env from template,
    # dropping CAMPO_FORGEJO_TOKEN unless re-enrolled.
    lead_access.re_enroll(
        install.PRIVATE, vars_["stack_components"].get("forgejo", {}).get("endpoint")
    )
    verify(vars_, request)
    install.save_inventory(vars_, install.PRIVATE / "inventory.json")
    (install.PRIVATE / "lead-model-pending").unlink(missing_ok=True)
    settings.atomic_json(verified, model)


def vault_only(request: dict[str, Any]) -> None:
    vars_ = inventory()
    vault.set_requested_inventory(vars_, request)
    components, sensitive = {}, {}
    if request["model"]:
        components["hermes"] = vars_["stack_components"]["hermes"]
        sensitive["hermes"] = vars_["stack_sensitive"]["hermes"]
        vault.update_workers(
            install.PRIVATE / "paperclip.compose.json",
            team.workers(install.PRIVATE),
            vault.worker_paths(install.STATE, vars_),
        )
    tools = tools_for(install.ROOT)
    install.play(
        vars_ | {"stack_components": components, "stack_sensitive": sensitive},
        tools=tools,
        inventory=install.PRIVATE / "vault-inventory.json",
    )
    if request["model"]:
        apply_slot_settings(vars_, tools)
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


def stage_upgrade(request: dict[str, Any]) -> None:
    tools = install.ROOT.parent / "inputs"
    metadata = json.loads((tools / "manifest.json").read_text())
    _, proxy = cache.manifests(tools / "venv/bin/python")
    model = request.get("model")
    vars_ = inventory()
    vault.set_requested_inventory(vars_, request)
    vars_["stack_local_images"] = {ref: bundle.alias(ref) for ref in metadata["images"]}
    vars_["ansible_python_interpreter"] = str(tools / "venv/bin/python")
    vars_["stack_components"]["paperclip"]["runtime_image"] = metadata[
        "paperclip_image"
    ]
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
        profile = data["services"][install.PROFILE]
        profile["volumes"] = [
            f"{install.ROOT}/components/agent-runtime/hermes/hire/report.py:/opt/native-hire/report.py:ro",
            f"{install.STATE}/paperclip/task-helper:/opt/native-hire/task-helper:ro",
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
    install.play(
        vars_,
        "deploy",
        tools=tools,
        inventory=install.PRIVATE / "upgrade.json",
    )
    if model:
        finish_team_upgrade(vars_["stack_components"]["forgejo"]["endpoint"], changed)
    verify(vars_, request)
    install.save_inventory(vars_, install.PRIVATE / "inventory.json")
    if model:
        settings.atomic_json(install.PRIVATE / "verified-model.json", model)


def finish_team_upgrade(forge_endpoint: str, default_changed: bool) -> None:
    directory = install.PRIVATE / "team"
    policy = managed_models.read(directory / team.POLICY)
    if not policy:
        return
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


def configure_packages(request: dict[str, Any]) -> bool:
    access_changed = install.save_network_access(request)
    configured = request.get("packages") or packages.saved(install.PRIVATE)
    changed = packages.configure(install.PRIVATE, request.get("packages"))
    # Reconcile a previously interrupted apply, a changed file or a changed setting.
    if configured or changed or access_changed:
        install.rewrite_firewall(install.PRIVATE)
    safety_age = install.package_safety_age(install.PRIVATE)
    for filename, services in (
        ("hermes.compose.json", [install.PROFILE]),
        ("paperclip.compose.json", team.workers(install.PRIVATE)),
    ):
        path = install.PRIVATE / filename
        if path.exists():
            changed = (
                packages.update_overlay(
                    path, services, install.PRIVATE, safety_age=safety_age
                )
                or changed
            )
    return changed


def require_idle(ports: dict[str, int]) -> None:
    api = Api(f"http://127.0.0.1:{ports['paperclip']}")
    wait_for_http(api, "/api/health")
    api.call(
        "/api/auth/sign-in/email",
        {
            "email": install.EMAIL,
            "password": (install.PRIVATE / "paperclip-password").read_text().strip(),
        },
    )
    for company in api.call("/api/companies"):
        if api.call(f"/api/companies/{company['id']}/live-runs"):
            raise RuntimeError(
                "Wait for active Paperclip runs to finish before upgrading."
            )


def install_sandbox(request: dict[str, Any]) -> None:
    os.environ.update(
        CAMPO_REQUIRE_PREPARED=str(int(request["prepared"])),
        CAMPO_INSTANCE_ID=request["instance_id"],
    )
    install.main(
        request["ports"],
        request.get("model"),
        request.get("api_key"),
        request.get("packages"),
        request,
    )
    verify(inventory(), request)
    if request.get("model"):
        settings.atomic_json(install.PRIVATE / "verified-model.json", request["model"])


def save_policies(request: dict[str, Any]) -> None:
    install.save_network_access(request)
    if "agent_approvals" in request:
        approvals.save(install.PRIVATE, request["agent_approvals"])
    if "actions" in request:
        actions.save(install.PRIVATE, request["actions"])


def main(mode: str, request: dict[str, Any]) -> None:
    os.umask(0o077)
    install.require_guest()
    file_checks.require_guest_mounts(mode, request)
    match mode:
        case "install" | "upgrade" | "model" | "vault":
            save_policies(request)
            apply_sandbox(mode, request)
        case "resume":
            verify_model(request.get("model"))
        case "packages":
            with team.deployment_lock(install.PRIVATE):
                configure_packages(request)
        case "reuse-inputs":
            previous = Path(request["previous_source"]).parent / "inputs"
            if bundle.reuse(install.ROOT.parent, previous):
                print("ready")
        case "idle":
            require_idle(request["ports"])
        case "preflight":
            bundle.admit(install.ROOT.parent)
        case _:
            raise RuntimeError("Unknown guest operation.")


def apply_sandbox(mode: str, request: dict[str, Any]) -> None:
    directory = install.PRIVATE / "team"
    access = request.get("forge_access")
    repository_access.validate_aliases(access, repository_access.aliases(directory))
    if mode == "install":
        install_sandbox(request)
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
    if request.get("board") or (install.PRIVATE / board.ENABLED).is_file():
        board.configure(
            request.get("board", False), inventory(), tools_for(install.ROOT)
        )
    delivery.apply_guest(request, install.PRIVATE, inventory())


if __name__ == "__main__":
    main(sys.argv[1], json.load(sys.stdin))
