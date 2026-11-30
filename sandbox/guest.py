"""Run a sandbox operation inside its own Lima guest."""

import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

from sandbox import bundle, cache, install, settings
from sandbox.health import check_hermes_model
from sandbox.services import FORGEJO_HEALTH_PATH

FILES = (
    "inventory.json",
    "model.json",
    "model-key",
    "hermes.env",
    "hermes.compose.json",
    "paperclip.compose.json",
    "verified-model.json",
)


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


def model_only(request: dict[str, Any]) -> None:
    vars_ = inventory()
    model = request["model"]
    key = request.get("api_key")
    verified = install.PRIVATE / "verified-model.json"
    if (
        verified.is_file()
        and json.loads(verified.read_text()) == model
        and install.read_model_key() == key
    ):
        verify(vars_, request)
        return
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
    verify(vars_, request)
    # Save the native inventory for the next upgrade, but never publish it on the host.
    install.save_inventory(vars_, install.PRIVATE / "inventory.json")
    settings.atomic_json(verified, model)


def snapshot(transaction: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", transaction):
        raise RuntimeError("Invalid sandbox transaction identifier.")
    return install.ROOT.parent / f"rollback-{transaction}"


def stage_upgrade(request: dict[str, Any]) -> None:
    before = snapshot(request["transaction"])
    tools = install.ROOT.parent / "inputs"
    metadata = json.loads((tools / "manifest.json").read_text())
    _, proxy = cache.manifests(tools / "venv/bin/python")
    temporary = before.with_suffix(".tmp")
    temporary.mkdir(exist_ok=True, mode=0o700)
    for name in FILES:
        path = install.PRIVATE / name
        if path.is_file():
            shutil.copy2(path, temporary / name)
    temporary.replace(before)
    model = request.get("model")
    vars_ = inventory()
    vars_["stack_local_images"] = {ref: bundle.alias(ref) for ref in metadata["images"]}
    vars_["ansible_python_interpreter"] = str(tools / "venv/bin/python")
    vars_["stack_components"]["paperclip"]["runtime_image"] = metadata[
        "paperclip_image"
    ]
    for name in ("paperclip", "zulip"):
        # Keep both the native Compose project directory and the previous checkout.
        live = install.STATE / name / "upstream"
        live.rename(before / f"{name}-upstream")
        live.symlink_to(tools / name, target_is_directory=True)
        vars_["stack_components"][name]["offline"] = True
    vars_["stack_components"]["forgejo"]["offline"] = True
    if model:
        apply_model(vars_, tools, model, request.get("api_key"))
        vars_["stack_components"]["hermes"].update(
            runtime_image=metadata["hermes_image"], offline=True
        )
        overlay = install.PRIVATE / "hermes.compose.json"
        data = json.loads(overlay.read_text())
        profile = data["services"][install.PROFILE]
        profile["volumes"] = [
            f"{install.ROOT}/examples/native-hermes-hire/report.py:/opt/native-hire/report.py:ro",
            f"{tools}/paperclip/packages/adapters/hermes/skills/paperclip-task-bridge/paperclip-task.mjs:/opt/native-hire/paperclip-task.mjs:ro",
        ]
        settings.atomic_json(overlay, data)
    install.prepare_dispatch(with_agent=model is not None, proxy=bundle.alias(proxy))
    install.play(
        vars_ | {"stack_backup_receipt": request["receipt"]},
        "upgrade",
        tools=tools,
        inventory=install.PRIVATE / "upgrade.json",
    )
    check_model(model, request.get("api_key"))
    install.save_inventory(vars_, install.PRIVATE / "inventory.json")
    if model:
        settings.atomic_json(install.PRIVATE / "verified-model.json", model)


def recover(request: dict[str, Any]) -> None:
    old_source = Path(request["previous_source"])
    before = snapshot(request["transaction"])
    if before.is_dir():
        for name in ("paperclip", "zulip"):
            saved = before / f"{name}-upstream"
            live = install.STATE / name / "upstream"
            if saved.exists():
                if live.is_symlink():
                    live.unlink()
                saved.rename(live)
        for name in FILES:
            saved = before / name
            path = install.PRIVATE / name
            if saved.is_file():
                write_private(path, saved.read_text())
            else:
                path.unlink(missing_ok=True)
        install.guarded_network(offline=offline(), install_tools=False)
        vars_ = inventory()
        vars_.pop("stack_backup_receipt", None)
        install.play(
            vars_ | {"stack_restore_receipt": request["receipt"]},
            "recover",
            root=old_source,
            tools=tools_for(old_source),
            inventory=install.PRIVATE / "restore.json",
        )
    else:
        # Staging failed before any service configuration or data could change.
        install.play(
            inventory(),
            "verify",
            root=old_source,
            tools=tools_for(old_source),
            inventory=install.PRIVATE / "verify.json",
        )
    model_path = install.PRIVATE / "model.json"
    check_model(
        json.loads(model_path.read_text()) if model_path.exists() else None,
        install.resume_model_key(None),
    )


def main(mode: str, request: dict[str, Any]) -> None:
    os.umask(0o077)
    install.require_guest()
    match mode:
        case "install":
            os.environ.update(
                CAMPO_REQUIRE_PREPARED=str(int(request["prepared"])),
                CAMPO_INSTANCE_ID=request["instance_id"],
            )
            install.main(request["ports"], request.get("model"), request.get("api_key"))
            verify(inventory(), request)
            if request.get("model"):
                settings.atomic_json(
                    install.PRIVATE / "verified-model.json", request["model"]
                )
        case "resume":
            check_model(request.get("model"), install.resume_model_key(None))
        case "model":
            model_only(request)
        case "preflight":
            bundle.admit(install.ROOT.parent)
        case "upgrade":
            stage_upgrade(request)
        case "recover":
            recover(request)
        case _:
            raise RuntimeError("Unknown guest operation.")


if __name__ == "__main__":
    main(sys.argv[1], json.load(sys.stdin))
