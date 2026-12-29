"""Check one gateway and its Model Context Protocol (MCP) tools during migration."""

import argparse
import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

# Calls Hermes's private _load_mcp_config and register_mcp_servers rather
# than `hermes mcp test` (checks only one server) or `hermes doctor --live`
# (calls tool backends and spends model quota). Retest this private interface
# whenever upgrading Hermes.
# Run inside the worker and isolate Hermes output from the JSON report:
# duplicate fd 1 for JSON output and redirect stdout and fd 1 to stderr before
# importing Hermes so startup messages or child logs cannot corrupt json.loads.
DISCOVER = """
import json
import os
import sys

_out_fd = os.dup(1)
os.dup2(2, 1)
sys.stdout = sys.stderr
from tools.mcp_tool_config import _load_mcp_config
from tools.mcp_tool_discovery import register_mcp_servers

servers = _load_mcp_config()
# A cached schema does not prove that the launcher works in this profile.
for config in servers.values():
    config['lazy'] = False
_payload = json.dumps(register_mcp_servers(servers)) + "\\n"
with os.fdopen(_out_fd, "w", encoding="utf-8") as _out:
    _out.write(_payload)
    _out.flush()
"""


def policy(path: Path, role: str) -> tuple[set[str], set[str]]:
    entry = json.loads(path.read_text())[role]
    if not isinstance(entry, dict) or entry.keys() - {"required", "optional"}:
        raise ValueError
    required, optional = entry["required"], entry.get("optional", [])
    # Accept Hermes MCP identifiers, not unrelated tools or control characters
    # in the report. Retest against registered names if Hermes changes its format.
    for names in (required, optional):
        if not isinstance(names, list) or not all(
            isinstance(name, str) and re.fullmatch(r"mcp_[A-Za-z0-9_-]+", name)
            for name in names
        ):
            raise ValueError
    if not required or set(required).intersection(optional):
        raise ValueError
    return set(required), set(optional)


def _api_server_port() -> int:
    raw = os.environ.get("API_SERVER_PORT", "")
    port = int(raw)
    if not 1 <= port <= 65535:
        raise ValueError("API_SERVER_PORT out of range")
    return port


def listening() -> bool:
    try:
        port = _api_server_port()
        host = os.environ.get("API_SERVER_HOST", "127.0.0.1")
        host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)  # noqa: S104 -- map wildcard to loopback, never bind it
        # A local connect should take milliseconds. After three seconds report
        # down; retest a busy bridge listener before shortening this grace period.
        with socket.create_connection((host, port), timeout=3):
            return True
    except (OSError, KeyError, ValueError, OverflowError):
        return False


def discover() -> tuple[set[str], bool]:
    # Hermes allows 120 seconds per wave of four servers, capped at 300.
    # Leave 30 seconds for startup and teardown or slow workers can exit 2.
    # Retest multiple waves when changing this or upgrading Hermes.
    result = subprocess.run(  # noqa: S603 -- fixed code and worker interpreter
        [sys.executable, "-I", "-c", DISCOVER],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=330,
        check=True,
    )
    names = json.loads(result.stdout)
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ValueError
    # Hermes forwards only the last eight lines. Node's error fields can
    # survive even when the headline is gone. Match them in the same error.
    node_tail = re.search(
        rb"code: 'EINVAL',\r?\n(?:.*errno: -?\d+,\r?\n)?.*syscall: 'listen'",
        result.stderr,
    )
    return set(names), b"listen EINVAL" in result.stderr or node_tail is not None


def check(path: Path, role: str) -> int:
    try:
        required, optional = policy(path, role)
    except (OSError, KeyError, TypeError, ValueError):
        print("Invalid or missing role policy. Migration not ready.")
        return 2
    try:
        _api_server_port()
    except ValueError:
        print("Invalid or missing API_SERVER_PORT. Migration not ready.")
        return 2
    up = listening()
    print("Gateway listener:", "up" if up else "down")
    if not os.environ.get("HERMES_HOME"):
        print("MCP discovery needs the worker profile. Migration not ready.")
        return 2
    try:
        tools, socket_error = discover()
    except (OSError, ValueError, subprocess.SubprocessError):
        print("MCP discovery failed. Migration not ready.")
        return 2
    missing = required - tools
    print(
        "Required MCP tools:",
        "missing " + ", ".join(sorted(missing)) if missing else "ready",
    )
    if absent := optional - tools:
        print("Optional MCP tools missing:", ", ".join(sorted(absent)))
    if missing or absent:
        if socket_error:
            print(
                "MCP launcher could not create a socket. Check temporary path length."
            )
        else:
            print(
                "Check server startup and tool filters. For tsx socket failures, check temporary path length."
            )
    ready = up and not missing
    print("Migration ready" if ready else "Migration not ready")
    return 0 if ready else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("policy", type=Path)
    parser.add_argument("role")
    args = parser.parse_args()
    sys.exit(check(args.policy, args.role))
