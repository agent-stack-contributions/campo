"""Render the Hermes service and agent profiles for a sandbox."""

import json
from typing import Any

from control_plane.sandbox import (
    approvals,
    board_chat,
    models,
    organization,
    packages,
    paperclip_cli,
    staffing,
)
from control_plane.sandbox.release import PACKAGE_DIR
from control_plane.sandbox.services import Agent
from control_plane.sandbox.settings import atomic_text, read_private


def hermes_config(
    inventory: dict[str, Any],
    paperclip_port: int,
    configured: Agent,
    model: dict[str, Any],
    api_key: str | None = None,
) -> None:
    from control_plane.sandbox import install

    files = install.PRIVATE / "hermes.compose.json"
    files.write_text(
        json.dumps(
            {
                "services": {
                    install.PROFILE: {
                        "networks": {"model": {"gw_priority": 1}},
                        "volumes": [
                            f"{install.ROOT}/components/agent-runtime/hermes/hire/report.py:/opt/native-hire/report.py:ro",
                            f"{install.STATE}/paperclip/task-helper:/opt/native-hire/task-helper:ro",
                            f"{install.ROOT}/components/agent-runtime/hermes/hire/campo_tool.py:/usr/local/bin/campo-tool:ro",
                            *paperclip_cli.mounts(install.PRIVATE),
                        ],
                    }
                },
                "networks": {
                    "model": {
                        "driver": "bridge",
                        "driver_opts": {
                            "com.docker.network.bridge.name": install.MODEL_BRIDGE
                        },
                    }
                },
            }
        )
    )
    packages.update_overlay(files, [install.PROFILE], install.PRIVATE)
    bot = configured.bot
    chat_host = inventory["stack_components"]["zulip"]["hostname"].partition(":")[0]
    env = install.PRIVATE / "hermes.env"
    atomic_text(
        env,
        f"API_SERVER_HOST=0.0.0.0\nAPI_SERVER_PORT=8642\nAPI_SERVER_KEY={install.token('gateway-key')}\n"
        f"PAPERCLIP_API_URL=http://paperclip:{paperclip_port}\nPAPERCLIP_BRIDGE_API_KEY={configured.bridge_key}\n"
        f"ZULIP_EMAIL={bot['email']}\nZULIP_API_KEY={bot['api_key']}\nZULIP_SITE=https://{chat_host}\n"
        f"ZULIP_ALLOWED_USERS={bot['owner_email']}\nZULIP_OWNER_EMAIL={bot['owner_email']}\n"
        "ZULIP_CHATMODE=onmessage\nZULIP_DM_POLICY=allowlist\n"
        "ZULIP_REQUIRE_MENTION=true"
        + (f"\nPAPERCLIP_API_KEY={configured.lead_key}" if configured.lead_key else "")
        + (
            f"\n{models.key_env(model, install.MODEL_KEY_ENV)}=" + api_key
            if api_key
            else ""
        )
        + "\n",
    )
    settings = managed_profile_config(model, api_key)
    paperclip_cli.register_skill(settings)
    if configured.lead_key:
        settings["platform_toolsets"]["api_server"].append("terminal")
    # Keep plugin settings that the model route rendered, such as the Claude egress proxy.
    board_chat.apply_zulip_config(settings)
    inventory["stack_components"]["hermes"] = {
        "mode": "managed",
        "installation": "new",
        "endpoint": "http://127.0.0.1:8642",
        "approvals": approvals.mode(install.PRIVATE),
        "gateway_network": install.NETWORK,
        "ca_bundle_file": str(install.PRIVATE / "zulip.crt"),
        "roles": [
            {
                "profile": install.PROFILE,
                "env_file": str(env),
                "configuration": settings,
                "instructions": (
                    organization.coordinator_instructions(
                        install.PRIVATE / "team",
                        (install.ROOT / PACKAGE_DIR / "team-lead.md").read_text()
                        + "\n"
                        + staffing.DEFAULT_RULES,
                    )
                    if configured.lead_key
                    else "Work on assigned tasks and record the result in Paperclip."
                ),
            }
        ],
    }
    inventory["stack_sensitive"]["hermes"] = {"compose_overlay": str(files)}


def managed_profile_config(model: dict[str, Any], key: str | None) -> dict[str, Any]:
    from control_plane.sandbox import install

    policy = json.loads(
        (
            install.ROOT / "components/agent-runtime/hermes/hire/policy.example.json"
        ).read_text()
    )
    return model_configuration(policy["profileConfig"], model, key)


def team_profile_config(model: dict[str, Any], key: str | None) -> dict[str, Any]:
    from control_plane.sandbox import install

    profile = managed_profile_config(model, key)
    paperclip_cli.register_skill(profile)
    profile["platform_toolsets"]["api_server"].append("terminal")
    return approvals.profile_config(profile, approvals.mode(install.PRIVATE))


def model_configuration(
    settings: dict[str, Any], model: dict[str, Any], api_key: str | None
) -> dict[str, Any]:
    from control_plane.sandbox import install

    return models.render(
        settings,
        model,
        models.key_env(model, install.MODEL_KEY_ENV) if api_key else None,
        guest=True,
    )


def read_model_key() -> str | None:
    from control_plane.sandbox import install

    return read_private(install.PRIVATE / "model-key")


def resume_model_key(api_key: str | None) -> str | None:
    from control_plane.sandbox import install

    model_key = install.read_model_key()
    saved_key = model_key
    env = install.PRIVATE / "hermes.env"
    prefixes = (f"{install.MODEL_KEY_ENV}=", f"{models.OAUTH_TOKEN_ENV}=")
    if saved_key is None and env.is_file():
        saved_key = (
            next(
                (
                    value
                    for line in env.read_text().splitlines()
                    if line.startswith(prefixes)
                    and (value := line.partition("=")[2].strip())
                ),
                None,
            )
            or None
        )
    if api_key is not None and api_key != saved_key:
        raise RuntimeError("Use a new sandbox name to change the model endpoint key.")
    if saved_key and model_key is None:
        atomic_text(install.PRIVATE / "model-key", saved_key + "\n")
    return saved_key
