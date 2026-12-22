"""Find sandbox helpers in the selected Campo source tree."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from control_plane.sandbox.settings import revision as commit_sha

ROOT = Path(__file__).resolve().parents[2]
GUEST = "/home/campo.guest/.local/share/campo"
PACKAGE_DIR = "control_plane/sandbox"

RUN_HELPER = """\
set -eu
directory=control_plane/sandbox
package=control_plane.sandbox
operation=$1
shift
case "$operation" in
    check) test -f "$PYTHONPATH/$directory/$1.py" ;;
    lock) exec python3 -c "from $package.forge import lock; lock()" ;;
    *) exec python3 -u -m "$package.$operation" "$@" ;;
esac
"""


def entrypoint(source: str, *arguments: str) -> list[str]:
    return [
        "env",
        f"PYTHONPATH={source}",
        f"CAMPO_GUEST_HOME={GUEST}",
        "sh",
        "-c",
        RUN_HELPER,
        "campo-guest",
        *arguments,
    ]


def revision_directory(revision: str, module: str) -> str:
    from control_plane.sandbox.vm import command

    target = f"{PACKAGE_DIR}/{module}.py"
    found = (
        command(
            [
                "git",
                "ls-tree",
                "--full-tree",
                "--name-only",
                commit_sha(revision),
                "--",
                target,
            ],
            capture=True,
        )
        .decode()
        .splitlines()
    )
    if target in found:
        return PACKAGE_DIR
    raise FileNotFoundError(f"{module}.py is missing from Campo revision {revision}.")


def check_optional_features(
    supports: Callable[[str, str], bool],
    source: str,
    desired: dict[str, Any],
    previous: dict[str, Any],
    hosted: dict[str, Any],
) -> None:
    """An older guest must not silently ignore new settings or leave them in place."""
    features = {
        "network_zones": "network zones",
        "compute": "compute",
        "worker_limits": "worker limits",
        "worker_parking": "worker parking",
        "experiments": "experiments",
    }
    requested = [name for name in features if name in (desired | previous)]
    if hosted or previous.get("project_tools"):
        features["tool_delivery"] = "hosted tool delivery"
        requested.insert(0, "tool_delivery")
    for feature in requested:
        if not supports(source, feature):
            raise RuntimeError(
                f"Select a Campo revision with {features[feature]} before applying."
            )
