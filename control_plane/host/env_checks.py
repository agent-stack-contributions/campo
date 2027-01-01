"""Environment-file and credential checks shared by `campo host doctor`."""

from __future__ import annotations

import os
import stat
from typing import TYPE_CHECKING

from control_plane.common.constants import CheckResult
from control_plane.host.delivery_targets import format_repo_label
from control_plane.host.paperclip_tools import check_env_file_key

if TYPE_CHECKING:
    from control_plane.host.config import HostConfig

# Pinned Hermes `claude-subscription-directsdk-experimental` plugin reads
# `CLAUDE_CODE_OAUTH_TOKEN` inside container runtimes. The legacy
# `claude-subscription` name runs against host-local interactive CLI auth and is
# intentionally not matched here. Re-verify both names in the pinned
# `CAMPO_HERMES_MANAGED_IMAGE` before upgrading Hermes.
CLAUDE_SUBSCRIPTION_PROVIDER = "claude-subscription-directsdk-experimental"
CLAUDE_OAUTH_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"  # noqa: S105 -- env var name


def doctor_delivery_token(config: HostConfig) -> list[CheckResult]:
    """Skip host credentials for agent-only Forgejo browsing."""
    results: list[CheckResult] = []
    gp = config.git_provider
    if gp.kind != "none" and (
        not gp.agent_token_file
        or gp.token_file
        or gp.token_env
        or config.delivery.enabled
        or config.scorecard.enabled
    ):
        tok_ok, tok_detail = git_token_present(config)
        label = format_repo_label(gp.repository, len(config.delivery.targets))
        results.append(
            CheckResult(
                f"git_provider:{gp.kind}",
                f"credentials ({label})",
                tok_ok,
                tok_detail,
                ""
                if tok_ok
                else "Set the configured token_env or create the 0600 token_file.",
            )
        )
    return results


def git_token_present(config: HostConfig) -> tuple[bool, str]:
    """Check whether the configured Git provider token file or env var exists."""
    gp = config.git_provider
    if gp.token_file is not None:
        if (
            gp.token_file.is_file()
            and gp.token_file.read_text(encoding="utf-8").strip()
        ):
            return True, f"token file present ({gp.token_file.name})"
        return False, f"token file missing or empty ({gp.token_file})"
    if gp.token_env is not None:
        if os.environ.get(gp.token_env):
            return True, f"env {gp.token_env} is set"
        return False, f"env {gp.token_env} is unset"
    return False, "no token_env or token_file configured"


def doctor_profile_env_files(config: HostConfig) -> list[CheckResult]:
    """Verify each Hermes profile's optional `0600` credential env file."""
    checks: list[CheckResult] = []
    for profile in config.hermes.profiles:
        env_file = profile.env_file
        if env_file is None:
            if (
                config.hermes.runtime == "container"
                and profile.model.provider == CLAUDE_SUBSCRIPTION_PROVIDER
            ):
                checks.append(
                    CheckResult(
                        f"hermes:{profile.id}:env",
                        f"credentials ({CLAUDE_OAUTH_TOKEN_ENV})",
                        False,
                        f"env_file missing for containerized {CLAUDE_SUBSCRIPTION_PROVIDER}",
                        (
                            f"Set hermes.profiles[{profile.id}].env_file to a 0600 file "
                            f"holding {CLAUDE_OAUTH_TOKEN_ENV}=<token>."
                        ),
                    )
                )
            continue
        if profile.model.provider == CLAUDE_SUBSCRIPTION_PROVIDER:
            ok, detail, fix = check_env_file_key(
                env_file,
                CLAUDE_OAUTH_TOKEN_ENV,
                fix_hint=(
                    f"Create {env_file} with mode 0600 holding "
                    f"{CLAUDE_OAUTH_TOKEN_ENV}=<token>."
                ),
            )
            checks.append(
                CheckResult(
                    f"hermes:{profile.id}:env",
                    f"credentials ({env_file.name})",
                    ok,
                    detail,
                    fix,
                )
            )
            continue
        if not env_file.is_file():
            checks.append(
                CheckResult(
                    f"hermes:{profile.id}:env",
                    f"env file ({env_file.name})",
                    False,
                    f"missing ({env_file})",
                    f"Create {env_file} with mode 0600 for this profile's credentials.",
                )
            )
            continue
        mode = stat.S_IMODE(env_file.stat().st_mode)
        mode_ok = mode == 0o600
        checks.append(
            CheckResult(
                f"hermes:{profile.id}:env",
                f"env file ({env_file.name})",
                mode_ok,
                f"0600 ({env_file.name})"
                if mode_ok
                else f"insecure mode {oct(mode)} ({env_file})",
                "" if mode_ok else f"Run `chmod 0600 {env_file}`.",
            )
        )
    return checks
