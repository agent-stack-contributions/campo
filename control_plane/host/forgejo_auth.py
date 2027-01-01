"""Container-only Forgejo access, separate from host service credentials."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from control_plane.clients.forgejo import ForgejoClient, paginate
from control_plane.clients.http import ClientError
from control_plane.common.constants import CheckResult
from control_plane.host.git_ca import doctor_cafile

if TYPE_CHECKING:
    from pathlib import Path

    from control_plane.host.config import HostConfig

MOUNT = "/run/secrets/forgejo.token"


def agent_warnings(config: HostConfig) -> list[str]:
    provider = config.git_provider
    if (
        provider.kind != "forgejo"
        or config.hermes.runtime != "container"
        or not any(profile.git_access for profile in config.hermes.profiles)
    ):
        return []
    errors = []
    try:
        origin = urlsplit(provider.url)
        valid = (
            origin.scheme == "https"
            and origin.hostname
            and origin.username is None
            and origin.port != 0
        )
    except ValueError:
        valid = False
    if not valid:
        errors.append(
            "Forgejo git_access requires an HTTPS git_provider.url without credentials; token not mounted"
        )
    if not provider.agent_token_file or not provider.agent_token_file.is_file():
        errors.append(
            "Forgejo git_access requires an existing git_provider.agent_token_file; token not mounted"
        )
    return errors


def write_askpass(directory: Path, url: str, mount: str = MOUNT) -> Path:
    """Use the image's Python URL parser for Git's quoted HTTPS prompts."""
    origin = urlsplit(url)
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o755)  # noqa: S103 -- read-only bind mount
    script = directory / "campo-git-askpass"
    script.write_text(
        f"""#!/usr/bin/env python3
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

match = re.fullmatch(r"(Username|Password) for '([^']+)': *", sys.argv[1])
if not match:
    sys.exit(1)
try:
    url = urlsplit(match[2])
    port = url.port if url.port is not None else 443
except ValueError:
    sys.exit(1)
if (url.scheme, url.hostname, port) != ('https', {origin.hostname!r}, {origin.port or 443}):
    sys.exit(1)
if match[1] == 'Username':
    # Forgejo accepts a non-empty placeholder Basic username (matching GitHub's
    # x-access-token convention) when authenticating with a personal access token
    # in the password field. Avoiding the bot username keeps host config smaller,
    # and keeping the token out of the username keeps it out of URL/auth prompts;
    # retest against real Forgejo before changing (tests/forgejo/test_forgejo_container_auth.py).
    print('x-access-token')
else:
    print(Path({mount!r}).read_text().strip())
""",
        encoding="utf-8",
    )
    os.chmod(script, 0o755)  # noqa: S103 -- executable by container UID
    return directory


def check_permissions(config: HostConfig, path: Path) -> CheckResult:
    """Inspect account permissions without attempting a write or printing API errors."""
    component = "git_provider:forgejo:permissions"
    label = "Forgejo agent account rights (not token scope)"
    try:
        token = path.read_text(encoding="utf-8").strip()
        if not token:
            raise ValueError
        with doctor_cafile(config) as cafile:
            client = ForgejoClient(config.git_provider.url, token, cafile=cafile)
            repos = paginate(client, "/user/repos")
        rights = [repo["permissions"]["push"] for repo in repos]
        if not all(isinstance(push, bool) for push in rights):
            raise ValueError
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
        detail = "Cannot check Forgejo repositories with agent_token_file"
        if isinstance(exc, ClientError) and exc.status == 403:
            detail += " (HTTP 403): check that the token has the read:user scope"
        return CheckResult(component, label, False, detail)
    writable = sum(rights)
    return CheckResult(
        component,
        label,
        True,
        f"Account can push to {writable} of {len(repos)} visible repositories",
        warning=bool(writable),
    )
