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


def write_credential_helper(directory: Path, url: str, mount: str = MOUNT) -> Path:
    """Write a non-executable Git credential helper invoked via python3.

    Keeping mode 0644 ensures `state_dir` partitions mounted `noexec` work out
    of the box without relying on `execve()` on the bind mount.
    """
    origin = urlsplit(url)
    expected_host = (origin.hostname or "").lower()
    expected_port = origin.port or 443
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o755)  # noqa: S103 -- traversed read-only by container UID
    (directory / "campo-git-askpass").unlink(missing_ok=True)
    script = directory / "campo-git-credential"
    script.write_text(
        f"""import sys
from pathlib import Path
from urllib.parse import urlsplit

if len(sys.argv) < 2 or sys.argv[1] != 'get':
    sys.exit(0)
fields = {{}}
for line in sys.stdin:
    text = line.rstrip('\\r\\n')
    if not text:
        break
    if '=' in text:
        key, value = text.split('=', 1)
        fields[key] = value
raw_url = fields.get('url', '')
if raw_url:
    parsed = urlsplit(raw_url)
    protocol = parsed.scheme.lower()
    host = (parsed.hostname or '').lower()
    try:
        port = parsed.port if parsed.port is not None else 443
    except ValueError:
        sys.exit(0)
else:
    protocol = fields.get('protocol', '').lower()
    raw_host = fields.get('host', '')
    if not raw_host or any(ch in raw_host for ch in '@/ ?#\\t'):
        sys.exit(0)
    try:
        parsed = urlsplit(f'https://{{raw_host}}')
        host = (parsed.hostname or '').lower()
        port = parsed.port if parsed.port is not None else 443
    except ValueError:
        sys.exit(0)
if protocol != 'https' or (host, port) != ({expected_host!r}, {expected_port}):
    sys.exit(0)
try:
    token = Path({mount!r}).read_text(encoding='utf-8').strip()
except OSError as exc:
    print(f'campo-git-credential: token file not readable: {{exc}}', file=sys.stderr)
    sys.exit(1)
if not token:
    print('campo-git-credential: token file is empty', file=sys.stderr)
    sys.exit(1)
# Forgejo accepts a non-empty placeholder Basic username (matching GitHub's
# x-access-token convention) when authenticating with a personal access token
# in the password field. Avoiding the bot username keeps host config smaller,
# and keeping the token out of the username keeps it out of URL/auth prompts;
# retest against real Forgejo before changing (tests/forgejo/test_forgejo_container_auth.py).
print('username=x-access-token')
print(f'password={{token}}')
""",
        encoding="utf-8",
    )
    os.chmod(script, 0o644)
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
