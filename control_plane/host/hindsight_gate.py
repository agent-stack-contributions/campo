"""Check a fresh managed gateway against a disposable, pre-seeded Hindsight bank."""

import argparse
import json
import os
import re
import secrets
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from control_plane.common.yaml_io import atomic_write_json
from control_plane.host.hindsight_image import BASE, VARIANT

URL = r"^https://[^/@?#]+/?$"
BANK = r"^[a-z][a-z0-9-]{0,59}$"
KEY = r"^[a-fA-F0-9]{64}$"
# Keep in parity with components/agent-runtime/hermes/deploy/tasks/hermes-memory-profile.yml.
SETTINGS = {
    "mode": "local_external",
    "auto_recall": True,
    "recall_sync": True,
    "auto_retain": False,
    "mirror_builtin_memory": False,
    "retain_cron": False,
    "retain_kanban": False,
    "page_tools": False,
    "timeout": 10,
    "recall_indicator": False,
    "retain_indicator": False,
}

# Run inside the same container, as the gateway user. A known answer catches
# providers that quietly return empty context on authentication errors.
PROBE = r"""
import json
from pathlib import Path
import requests
from plugins.memory import find_provider_dir, load_memory_provider
from hermes_cli.config import load_config

home = Path("/opt/data")
config = json.loads((home / "hindsight/config.json").read_text())
name = load_config()["memory"]["provider"]
if name != "hindsight" or find_provider_dir(name).resolve() != Path("/opt/agent-plugins/hindsight"):
    raise SystemExit(1)
provider = load_memory_provider(name)
if not provider or not provider.is_available():
    raise SystemExit(1)
query = "What is the Campo gateway verification phrase?"
url = config["api_url"].rstrip("/") + "/v1/default/banks/" + config["bank_id"] + "/memories/recall"
if requests.post(url, json={"query": query}, timeout=10, allow_redirects=False).status_code != 401:
    raise SystemExit(1)
provider.initialize(session_id="campo-gate", hermes_home=str(home), platform="api_server")
if "violet orchard compass" not in provider.prefetch(query, session_id="campo-gate").lower():
    raise SystemExit(1)
"""


def profile(home: Path, url: str, bank: str, key_file: Path) -> None:
    if not re.fullmatch(URL, url) or not re.fullmatch(BANK, bank):
        raise ValueError("Expected an HTTPS origin and a valid bank name")
    if not key_file.is_absolute():
        raise ValueError("Expected an absolute path to a private 0600 key file")
    mode = key_file.lstat().st_mode
    if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
        raise ValueError("Expected an absolute path to a private 0600 key file")
    key = key_file.read_text(encoding="ascii", errors="replace").strip()
    if not re.fullmatch(KEY, key):
        raise ValueError("Invalid Hindsight key format")
    (home / "plugins").mkdir(mode=0o700)
    (home / "plugins/hindsight").symlink_to("/opt/agent-plugins/hindsight")
    (home / "hindsight").mkdir(mode=0o700)
    atomic_write_json(
        home / "hindsight/config.json",
        dict(SETTINGS, api_url=url, bank_id=bank, api_key=key),
    )
    atomic_write_json(
        home / "config.yaml",
        {
            # Standalone mode boots the local API server without requiring the full
            # multi-service Compose topology; changing it breaks the localhost /health probe.
            "gateway": {"standalone": True},
            "memory": {"provider": "hindsight"},
            "plugins": {"enabled": ["hindsight"]},
        },
    )


def checked_image() -> str:
    images = subprocess.check_output(  # noqa: S603
        ["docker", "image", "inspect", BASE, VARIANT]  # noqa: S607
    )
    base, variant = json.loads(images)
    layers = base["RootFS"]["Layers"]
    actual = variant["RootFS"]["Layers"]
    if not layers or len(actual) <= len(layers) or actual[: len(layers)] != layers:
        raise ValueError("Build the variant from the pinned managed Hermes image first")
    return str(variant["Id"])


def run(home: Path) -> None:
    uid, gid = os.getuid(), os.getgid()
    if not uid or not gid:
        raise ValueError("Run as a non-root host operator")
    env = {
        "HERMES_HOME": "/opt/data",
        # Skip automatic config migration on the fresh disposable probe profile;
        # enabling it can rewrite config.yaml before provider discovery runs.
        "HERMES_SKIP_CONFIG_MIGRATION": "1",
        "HERMES_UID": str(uid),
        "HERMES_GID": str(gid),
        "API_SERVER_HOST": "127.0.0.1",
        "API_SERVER_PORT": "8642",
        "API_SERVER_KEY": secrets.token_urlsafe(32),
    }
    options = [flag for name in env for flag in ("-e", name)]
    cid = subprocess.check_output(  # noqa: S603
        [  # noqa: S607
            "docker",
            "run",
            "-d",
            "--pull=never",
            # Disable Docker's log driver so auth or memory probe output is never
            # persisted in the daemon's log store.
            "--log-driver=none",
            "-v",
            f"{home}:/opt/data",
            *options,
            "-e",
            "HOME=/opt/data",
            checked_image(),
            "gateway",
            "run",
        ],
        env={**os.environ, **env},
        text=True,
    ).strip()
    try:
        execute = ["docker", "exec", "-u", f"{uid}:{gid}", "-w", "/opt/hermes", cid]
        # Allow up to 60 s for cold gateway boot on loaded hosts; shorter values
        # risk false failures during startup, longer delays feedback on broken images.
        for _ in range(60):
            if (
                subprocess.run(  # noqa: S603
                    [
                        *execute,
                        "curl",
                        "-fs",
                        "--max-time",
                        "2",
                        "http://127.0.0.1:8642/health",
                    ],
                    capture_output=True,
                ).returncode
                == 0
            ):
                break
            time.sleep(1)
        else:
            raise SystemExit("Gateway health check failed")
        # Cap the recall probe at 60 s to match the health wait and cover TLS +
        # external Hindsight recall latency without hanging indefinitely.
        result = subprocess.run(  # noqa: S603
            [*execute, "/opt/hermes/.venv/bin/python", "-c", PROBE],
            capture_output=True,
            timeout=60,
        )
        if result.returncode:
            raise SystemExit("Provider discovery or authenticated recall failed")
        print(
            "Gateway healthy. Provider loaded. Anonymous recall denied. Seed phrase recalled."
        )
    finally:
        subprocess.run(  # noqa: S603
            ["docker", "rm", "-fv", cid],  # noqa: S607
            check=True,
            stdout=subprocess.DEVNULL,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("bank")
    parser.add_argument("key_file", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        profile(home, args.url, args.bank, args.key_file)
        run(home)


if __name__ == "__main__":
    main()
