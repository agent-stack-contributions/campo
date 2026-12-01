"""Run a sandbox operation inside its own Lima guest."""

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

from sandbox import bundle, cache, install, packages, settings, team
from sandbox.health import check_hermes_model
from sandbox.services import FORGEJO_HEALTH_PATH, Api, wait_for_http


def inventory() -> dict[str, Any]:
    data: dict[str, Any] = json.loads((install.PRIVATE / "inventory.json").read_text())
    host: dict[str, Any] = data["all"]["children"]["agent_stack"]["hosts"]["localhost"]
    forgejo = host["stack_components"].get("forgejo")
    if forgejo and forgejo.get("health_url") == forgejo["endpoint"] + "/api/v1/version":
        forgejo["health_url"] = forgejo["endpoint"] + FORGEJO_HEALTH_PATH
    return host


def tools_for(source: Path) -> Path:
    staged = source.parent / "inputs"
    return staged if (staged / "venv/bin/ansible-playbook").is_file() else install.HOME


def offline() -> bool:
    # Older guests recorded the policy only in the persistent nftables file.
    policy = Path("/etc/nftables.conf")
    return (install.PRIVATE / "offline").exists() or (
        policy.is_file()
        and any(
            line.strip() == "oifname @uplinks counter reject"
            for line in policy.read_text().splitlines()
        )
    )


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
    prefix = f"{install.MODEL_KEY_ENV}="
    lines = [
        line for line in env.read_text().splitlines() if not line.startswith(prefix)
    ]
    if key is not None:
        lines.append(prefix + key)
    write_private(env, "\n".join(lines) + "\n")
    if key is not None:
        write_private(install.PRIVATE / "model-key", key + "\n")
    else:
        (install.PRIVATE / "model-key").unlink(missing_ok=True)
    settings.atomic_json(install.PRIVATE / "model.json", model)
    install.guarded_network(offline=offline(), install_tools=False)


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
    check_model(request.get("model"), install.resume_model_key(None))


def check_model(model: dict[str, Any] | None, key: str | None) -> None:
    if model:
        check_hermes_model(install.PROFILE, model["name"], model["port"], key)


def change_team_model(model: dict[str, Any], key: str | None) -> bool:
    directory = install.PRIVATE / "team"
    policy = directory / "hermes-profile-policy.json"
    if not policy.is_file():
        return False
    current = json.loads((install.PRIVATE / "model.json").read_text())
    if current == model and install.read_model_key() == key:
        return True
    managed = json.loads(policy.read_text())
    api = team.paperclip_owner(directory, managed)
    company = managed["companyId"]
    if any(
        (agent.get("adapterConfig") or {}).get("managedProfile")
        and agent["lifecycleState"] != "terminated"
        for agent in api.call(f"/api/companies/{company}/agents")
    ):
        raise RuntimeError(
            "Retire the managed teammates before changing the team's model or key."
        )
    managed["profileConfig"] = install.team_profile_config(model, key)
    settings.atomic_json(policy, managed)
    install.save_team_model_key(key)
    return True


def apply_slot_settings(vars_: dict[str, Any], tools: Path) -> None:
    scoped = vars_ | {
        "stack_components": {"paperclip": vars_["stack_components"]["paperclip"]},
        "stack_sensitive": {"paperclip": vars_["stack_sensitive"]["paperclip"]},
        "stack_apply_services": [
            f"slot-{uid}{suffix}"
            for uid, _, _ in team.slots(install.PRIVATE)
            for suffix in ("", "-dashboard")
        ],
    }
    if scoped["stack_apply_services"]:
        install.play(
            scoped, tools=tools, inventory=install.PRIVATE / "team-inventory.json"
        )


def model_only(request: dict[str, Any]) -> None:
    vars_ = inventory()
    packages_changed = configure_packages(request)
    model = request["model"]
    key = request.get("api_key")
    verified = install.PRIVATE / "verified-model.json"
    if (
        not packages_changed
        and verified.is_file()
        and json.loads(verified.read_text()) == model
        and install.read_model_key() == key
    ):
        verify(vars_, request)
        return
    slots_changed = change_team_model(model, key)
    verified.unlink(missing_ok=True)
    scoped = vars_ | {
        "stack_components": {"hermes": vars_["stack_components"]["hermes"]},
        "stack_sensitive": {"hermes": vars_["stack_sensitive"]["hermes"]},
    }
    tools = tools_for(install.ROOT)
    apply_model(scoped, tools, model, key)
    install.play(
        scoped, tools=tools, inventory=install.PRIVATE / "model-inventory.json"
    )
    if slots_changed or packages_changed:
        apply_slot_settings(vars_, tools)
    verify(vars_, request)
    # Save the native inventory for the next upgrade, but never publish it on the host.
    install.save_inventory(vars_, install.PRIVATE / "inventory.json")
    settings.atomic_json(verified, model)


def stage_upgrade(request: dict[str, Any]) -> None:
    tools = install.ROOT.parent / "inputs"
    metadata = json.loads((tools / "manifest.json").read_text())
    _, proxy = cache.manifests(tools / "venv/bin/python")
    model = request.get("model")
    vars_ = inventory()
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
        change_team_model(model, request.get("api_key"))
        apply_model(vars_, tools, model, request.get("api_key"))
        vars_["stack_components"]["hermes"].update(
            runtime_image=metadata["hermes_image"], offline=True
        )
        overlay = install.PRIVATE / "hermes.compose.json"
        data = json.loads(overlay.read_text())
        profile = data["services"][install.PROFILE]
        profile["volumes"] = [
            f"{install.ROOT}/examples/native-hermes-hire/report.py:/opt/native-hire/report.py:ro",
            f"{install.STATE}/paperclip/task-helper:/opt/native-hire/task-helper:ro",
        ]
        settings.atomic_json(overlay, data)
    install.prepare_dispatch(with_agent=model is not None, proxy=bundle.alias(proxy))
    if model and (install.PRIVATE / "team").is_dir():
        install.prepare_team(
            metadata["managed_hermes_image"],
            model,
            request.get("api_key"),
        )
    configure_packages(request)
    install.play(
        vars_,
        "deploy",
        tools=tools,
        inventory=install.PRIVATE / "upgrade.json",
    )
    verify(vars_, request)
    install.save_inventory(vars_, install.PRIVATE / "inventory.json")
    if model:
        settings.atomic_json(install.PRIVATE / "verified-model.json", model)


def configure_packages(request: dict[str, Any]) -> bool:
    configured = request.get("packages") or packages.saved(install.PRIVATE)
    changed = packages.configure(install.PRIVATE, request.get("packages"))
    # Reconcile a previously interrupted apply as well as a changed file.
    if configured or changed:
        install.guarded_network(offline=True, install_tools=False)
    for filename, services in (
        ("hermes.compose.json", [install.PROFILE]),
        ("paperclip.compose.json", team.workers(install.PRIVATE)),
    ):
        path = install.PRIVATE / filename
        if path.exists():
            changed = (
                packages.update_overlay(path, services, install.PRIVATE) or changed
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
        request.get("browser_urls"),
    )
    verify(inventory(), request)
    if request.get("model"):
        settings.atomic_json(install.PRIVATE / "verified-model.json", request["model"])


def main(mode: str, request: dict[str, Any]) -> None:
    os.umask(0o077)
    install.require_guest()
    match mode:
        case "install":
            install_sandbox(request)
        case "resume":
            check_model(request.get("model"), install.resume_model_key(None))
        case "packages":
            with team.deployment_lock(install.PRIVATE):
                configure_packages(request)
        case "model":
            with team.deployment_lock(install.PRIVATE):
                model_only(request)
        case "reuse-inputs":
            previous = Path(request["previous_source"]).parent / "inputs"
            if bundle.reuse(install.ROOT.parent, previous):
                print("ready")
        case "idle":
            require_idle(request["ports"])
        case "preflight":
            bundle.admit(install.ROOT.parent)
        case "upgrade":
            with team.deployment_lock(install.PRIVATE):
                stage_upgrade(request)
        case _:
            raise RuntimeError("Unknown guest operation.")


if __name__ == "__main__":
    main(sys.argv[1], json.load(sys.stdin))
