"""Render user systemd units and config.yaml for connected-host Hermes identities."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from control_plane.chat.zulip import apply_zulip_config
from control_plane.host.feedback.config import feedback_mcp_entry
from control_plane.host.git_ca import bundle_path
from control_plane.host.mcp import render_mcp_servers
from control_plane.host.paperclip_tools import (
    PaperclipConfig,
    profile_paperclip_env,
    render_paperclip_mcp_entry,
)
from control_plane.systemd import ServiceSpec, render_service

if TYPE_CHECKING:
    from control_plane.host.config import HermesProfile, HostConfig


def systemd_unit_name(host_name: str, profile_id: str) -> str:
    return f"campo-hermes-{host_name}-{profile_id}.service"


def git_identity_env(profile: HermesProfile) -> dict[str, str]:
    if profile.git is None:
        return {}
    return {
        "GIT_AUTHOR_NAME": profile.git.name,
        "GIT_COMMITTER_NAME": profile.git.name,
        "GIT_AUTHOR_EMAIL": profile.git.email,
        "GIT_COMMITTER_EMAIL": profile.git.email,
    }


def paperclip_api_url(paperclip: PaperclipConfig, runtime: str) -> str:
    """Return the internal Paperclip API base URL reachable by Hermes."""
    host = "127.0.0.1" if runtime == "host" else "paperclip"
    return f"http://{host}:{paperclip.port}"


def hermes_profile_config(
    profile: HermesProfile,
    *,
    profile_dir: Path,
    skills_dir: str | None = None,
    config: HostConfig,
) -> dict[str, Any]:
    """Minimal Hermes config.yaml keeping Hermes defaults and explicit model binding."""
    model: dict[str, Any] = {
        "provider": profile.model.provider,
        "default": profile.model.name,
    }
    if profile.model.base_url:
        model["base_url"] = profile.model.base_url
    if profile.model.reasoning_effort:
        model["reasoning_effort"] = profile.model.reasoning_effort
    cfg: dict[str, Any] = {"model": model, "gateway": {"standalone": True}}
    if profile.approvals is not None:
        cfg.setdefault("approvals", {})["mode"] = profile.approvals
    if skills_dir:
        # Depends on Hermes `skills.external_dirs` support (verified on the pinned
        # CAMPO_HERMES_MANAGED_IMAGE in components/build/pins.env). If absent in a
        # different Hermes version, skills silently stop loading; verify with
        # `hermes skills list` and `tools.skills_tool.skill_view` before bumping Hermes.
        cfg["skills"] = {"external_dirs": [skills_dir]}
    mcp_servers = render_mcp_servers(profile.mcp_servers) if profile.mcp_servers else {}
    if profile.paperclip is not None and profile.paperclip.mcp_enabled:
        runtime = config.hermes.runtime
        mcp_servers["paperclip"] = render_paperclip_mcp_entry(
            paperclip_api_url(config.paperclip, runtime),
            config.paperclip,
            profile.paperclip,
            profile.role,
            (profile_dir if runtime == "host" else Path("/opt/data")) / "paperclip.mjs",
        )
    feedback_entry = feedback_mcp_entry(config.feedback, profile, config.hermes.runtime)
    if feedback_entry is not None:
        mcp_servers["feedback"] = feedback_entry
    if mcp_servers:
        # Depends on Hermes `mcp_servers` and `tools` filtering support
        # (verified via mcp_tool_config and mcp_security on the pinned image).
        cfg["mcp_servers"] = mcp_servers
    # Only enable Hermes's direct Zulip plugin under legacy `ingress: hermes`. Enabling
    # it alongside Paperclip's native Zulip receiver double-polls the same bot account
    # and produces duplicate replies.
    if (
        profile.zulip is not None
        and profile.zulip.enabled
        and config.zulip.ingress == "hermes"
    ):
        apply_zulip_config(cfg)
    return cfg


def hermes_systemd_unit(
    config: HostConfig,
    profile: HermesProfile,
    profile_dir: Path,
    gateway_env: Path,
    *,
    zulip_env: dict[str, str],
) -> str:
    """Render a user systemd unit for one native host Hermes identity."""
    environment = [
        ("HERMES_HOME", str(profile_dir)),
        ("API_SERVER_HOST", config.hermes.listen_host),
        ("API_SERVER_PORT", str(profile.port)),
        ("PAPERCLIP_API_URL", paperclip_api_url(config.paperclip, "host")),
    ]
    environment.extend(
        profile_paperclip_env(config.paperclip, profile.paperclip).items()
    )
    environment.extend(zulip_env.items())
    if profile.git_access and config.git_provider.ca_file:
        environment.append(("GIT_SSL_CAINFO", str(bundle_path(config))))
    environment.extend(git_identity_env(profile).items())
    env_files = [str(gateway_env)]
    if profile.env_file is not None:
        env_files.append(f"-{profile.env_file}")
    # Systemd requires an absolute path in ExecStart; wrap bare command names with
    # /usr/bin/env so the unit passes `systemd-analyze verify` while resolving PATH.
    exe = config.hermes.executable
    exec_start = (
        f"{exe} gateway run"
        if Path(exe).is_absolute()
        else f"/usr/bin/env {exe} gateway run"
    )
    return render_service(
        ServiceSpec(
            description=(
                f"Campo Hermes identity {profile.name} ({config.name}/{profile.id})"
            ),
            service_type="simple",
            after=("network-online.target",),
            working_directory=profile_dir,
            environment=tuple(environment),
            environment_files=tuple(env_files),
            exec_start=exec_start,
            restart="on-failure",
            restart_sec=5,
            wanted_by="default.target",
        )
    )
