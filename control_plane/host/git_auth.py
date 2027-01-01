"""Runtime-only Git credentials for opted-in Hermes containers."""

from __future__ import annotations

import os
import shlex
import stat
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from control_plane.common.constants import CheckResult
from control_plane.host.forgejo_auth import (
    MOUNT,
    agent_warnings,
    check_permissions,
    write_askpass,
)

if TYPE_CHECKING:
    from control_plane.host.config import HermesProfile, HostConfig

CONTAINER_GITHUB_TOKEN_PATH = "/run/secrets/github.token"  # noqa: S105 -- container mount path
CONTAINER_GIT_AUTH_BIN = "/opt/campo-git-auth/bin"
# Includes `/opt/hermes/.venv/bin` (from `nousresearch/hermes-agent` base image)
# ahead of system bins so `hermes` and Python CLIs remain resolvable alongside
# `/usr/local/bin/{claude,pueue,uv,gh,paperclip-mcp-server}`. Retest `which hermes`
# and `which gh` inside a managed container whenever bumping `HERMES_BASE_IMAGE`.
CONTAINER_GIT_PATH = (
    f"{CONTAINER_GIT_AUTH_BIN}:/opt/hermes/.venv/bin:"
    "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
)


def _github_host(git_url: str) -> str:
    """Resolve the Git HTTPS host from `git_provider.url` (default `github.com`)."""
    host = (urlsplit(git_url).hostname or "").lower()
    if not host or host == "api.github.com":
        return "github.com"
    return host


def _askpass_script(git_host: str, token_path: str) -> str:
    quoted_host = shlex.quote(git_host.lower())
    quoted_token = shlex.quote(token_path)
    return f"""#!/bin/sh
set -eu
prompt=${{1:-}}
allowed_host={quoted_host}
token_file={quoted_token}
first_quoted=$(printf '%s' "$prompt" | sed -nE "s/^[^']*'([^']+)'.*/\\1/p")
case "$first_quoted" in
    https://*) ;;
    *)
        printf 'campo-git-askpass: refusing credentials for non-HTTPS or unquoted prompt\\n' >&2
        exit 1
        ;;
esac
prompt_host=$(printf '%s' "$first_quoted" | sed -nE 's#^https://([^/@[:space:]]+@)?([^/:[:space:]]+)(:[0-9]+)?(/.*)?$#\\2#p' | tr '[:upper:]' '[:lower:]')
if [ -z "$prompt_host" ] || [ "$prompt_host" != "$allowed_host" ]; then
    printf 'campo-git-askpass: refusing credentials for unmatched host prompt\\n' >&2
    exit 1
fi
case "$prompt" in
    *Username*) printf '%s\\n' "x-access-token" ;;
    *)
        if [ ! -r "$token_file" ]; then
            printf 'campo-git-askpass: token file not readable: %s\\n' "$token_file" >&2
            exit 1
        fi
        tr -d '\\r\\n' < "$token_file"
        printf '\\n'
        ;;
esac
"""


def _gh_wrapper_script(
    token_path: str, wrapper_dir: str, git_host: str = "github.com"
) -> str:
    quoted_wrapper = shlex.quote(wrapper_dir)
    quoted_token = shlex.quote(token_path)
    quoted_host = shlex.quote(git_host.lower())
    return f"""#!/bin/sh
set -eu
wrapper_dir={quoted_wrapper}
token_file={quoted_token}
gh_host={quoted_host}
# gh defaults to github.com; point it at the configured host for GitHub
# Enterprise so `gh repo view` uses the same host the askpass helper allows.
# Leave an explicitly set GH_HOST alone, and leave github.com implicit.
if [ "$gh_host" != "github.com" ] && [ -z "${{GH_HOST:-}}" ]; then
    GH_HOST=$gh_host
    export GH_HOST
fi
# gh reads GH_TOKEN only for github.com, *.ghe.com and github.localhost;
# any other host is a GitHub Enterprise Server host and needs
# GH_ENTERPRISE_TOKEN instead (see `gh help environment`). Setting only
# GH_TOKEN for a GHES host leaves gh without a login. Choose the token
# variable from the configured host ($gh_host), never from an explicit
# GH_HOST: an explicit GH_HOST naming a different host must not receive
# this host's file token, so in that case inject nothing and let gh use
# its own config or environment. (GH_ENTERPRISE_TOKEN applies to every
# enterprise host, so a `gh api --hostname other.example` call without
# GH_HOST still sees it; that is gh's own semantics, not this wrapper
# leaking a token to a host it was not configured for.)
if [ -n "${{GH_HOST:-}}" ] && [ "$(printf '%s' "$GH_HOST" | tr '[:upper:]' '[:lower:]')" != "$gh_host" ]; then
    inject_token=0
else
    inject_token=1
    case "$gh_host" in
        github.com|github.localhost|*.ghe.com|*.github.com) is_ghes=0 ;;
        *) is_ghes=1 ;;
    esac
fi
clean_path=""
old_ifs=$IFS
IFS=:
for entry in ${{PATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}}; do
    if [ "$entry" = "$wrapper_dir" ] || [ -z "$entry" ]; then
        continue
    fi
    if [ -z "$clean_path" ]; then
        clean_path=$entry
    else
        clean_path="$clean_path:$entry"
    fi
done
IFS=$old_ifs
real_gh=$(PATH="$clean_path" command -v gh || true)
if [ -z "$real_gh" ]; then
    printf 'gh binary not found on PATH\\n' >&2
    exit 127
fi
if [ "$inject_token" = "1" ] && [ "$is_ghes" = "1" ]; then
    if [ -z "${{GH_ENTERPRISE_TOKEN:-}}" ] && [ -z "${{GITHUB_ENTERPRISE_TOKEN:-}}" ]; then
        if [ ! -r "$token_file" ]; then
            printf 'gh wrapper: token file not readable: %s\\n' "$token_file" >&2
            exit 1
        fi
        GH_ENTERPRISE_TOKEN=$(tr -d '\\r\\n' < "$token_file")
        export GH_ENTERPRISE_TOKEN
    fi
elif [ "$inject_token" = "1" ] && [ -z "${{GH_TOKEN:-}}" ] && [ -z "${{GITHUB_TOKEN:-}}" ]; then
    if [ ! -r "$token_file" ]; then
        printf 'gh wrapper: token file not readable: %s\\n' "$token_file" >&2
        exit 1
    fi
    GH_TOKEN=$(tr -d '\\r\\n' < "$token_file")
    export GH_TOKEN
fi
exec "$real_gh" "$@"
"""


def git_auth_bin_dir(state_dir: Path) -> Path:
    """Return the host directory holding container `campo-git-askpass` and `gh`."""
    return state_dir / "git-auth" / "bin"


def _container_token(config: HostConfig) -> Path | None:
    if config.hermes.runtime != "container":
        return None
    provider = config.git_provider
    if provider.kind == "forgejo" and not agent_warnings(config):
        return provider.agent_token_file
    return provider.token_file if provider.kind == "github" else None


def write_container_git_auth_scripts(
    state_dir: Path,
    *,
    git_host: str = "github.com",
    token_path: str = CONTAINER_GITHUB_TOKEN_PATH,
    wrapper_dir: str = CONTAINER_GIT_AUTH_BIN,
) -> Path:
    """Write executable `0755` host-scoped `campo-git-askpass` and `gh` wrappers."""
    bin_dir = git_auth_bin_dir(state_dir)
    bin_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(bin_dir, 0o755)  # noqa: S103 -- traversed read-only by container UID
    for name, body in (
        ("campo-git-askpass", _askpass_script(git_host, token_path)),
        ("gh", _gh_wrapper_script(token_path, wrapper_dir, git_host)),
    ):
        target = bin_dir / name
        target.write_text(body, encoding="utf-8")
        os.chmod(target, 0o755)  # noqa: S103 -- executed read-only by container UID
    return bin_dir


def apply_container_git_auth(
    config: HostConfig,
    profile: HermesProfile,
    env: dict[str, str],
    volumes: list[str],
    auth_bin_dir: Path | None,
) -> None:
    """Mount only the credential selected for this provider and profile."""
    token = _container_token(config)
    if auth_bin_dir is None or token is None or not profile.git_access:
        return
    mount = (
        MOUNT if config.git_provider.kind == "forgejo" else CONTAINER_GITHUB_TOKEN_PATH
    )
    volumes.append(f"{token}:{mount}:ro")
    volumes.append(f"{auth_bin_dir}:{CONTAINER_GIT_AUTH_BIN}:ro")
    env["GIT_ASKPASS"] = f"{CONTAINER_GIT_AUTH_BIN}/campo-git-askpass"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["PATH"] = CONTAINER_GIT_PATH


def doctor_container_git_auth(config: HostConfig) -> list[CheckResult]:
    """Verify the profile credential and, for Forgejo, check account rights."""
    kind = config.git_provider.kind
    if kind == "forgejo":
        if errors := agent_warnings(config):
            return [
                CheckResult(
                    "git_provider:forgejo:agent",
                    "container Git access",
                    False,
                    "; ".join(errors),
                )
            ]
        if not any(p.git_access for p in config.hermes.profiles):
            return []
    token_file = _container_token(config)
    if token_file is None or not token_file.is_file():
        return []
    checks = _file_checks(config, token_file)
    if kind == "forgejo" and all(c.ok for c in checks):
        checks.append(check_permissions(config, token_file))
    return checks


def _file_checks(config: HostConfig, token_file: Path) -> list[CheckResult]:
    kind = config.git_provider.kind
    info = token_file.stat()
    mode = stat.S_IMODE(info.st_mode)
    mode_ok = mode == 0o600
    checks = [
        CheckResult(
            f"git_provider:{kind}:mode",
            f"token permissions ({token_file.name})",
            mode_ok,
            f"0600 ({token_file.name})"
            if mode_ok
            else f"insecure mode {oct(mode)} ({token_file})",
            "" if mode_ok else f"Run `chmod 0600 {token_file}`.",
        )
    ]
    from control_plane.host.render import _profile_host_ids

    for profile in config.hermes.profiles:
        if not profile.git_access:
            continue
        pdir = config.state_dir / "hermes" / profile.id
        host_ids = _profile_host_ids(pdir)
        # Fallback UID 10000 matches the `managed` target in
        # components/agent-runtime/hermes/image/hermes.Dockerfile, which inherits
        # `hermes:x:10000:10000` from the upstream `nousresearch/hermes-agent` base
        # image (unlike `standing`, which remaps `hermes` to UID 1000) when the
        # profile directory does not exist yet. A mismatch prevents Hermes from
        # reading the 0600 token mount. Verify `id -u hermes` inside the pinned
        # image before changing this fallback.
        container_uid = host_ids[0] if host_ids is not None else 10000
        if info.st_uid != container_uid:
            checks.append(
                CheckResult(
                    f"git_provider:{kind}:owner:{profile.id}",
                    f"token owner ({token_file.name})",
                    False,
                    f"token UID {info.st_uid} != container UID {container_uid}",
                    f"Ensure {token_file} is owned by UID {container_uid} so Hermes can read it.",
                )
            )
    return checks


def ensure_auth_scripts_if_needed(config: HostConfig) -> Path | None:
    """Create helper scripts when any container profile enables Git access."""
    if _container_token(config) is None:
        return None
    if not any(p.git_access for p in config.hermes.profiles):
        return None
    if config.git_provider.kind == "forgejo":
        # Never reuse a directory containing a GitHub gh wrapper.
        return write_askpass(
            config.state_dir / "git-auth" / "forgejo", config.git_provider.url
        )
    return write_container_git_auth_scripts(
        config.state_dir,
        git_host=_github_host(config.git_provider.url),
    )
