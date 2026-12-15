"""Find sandbox helpers in the selected Campo source tree."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from control_plane.sandbox.settings import revision as commit_sha

ROOT = Path(__file__).resolve().parents[2]
GUEST = "/home/campo.guest/.local/share/campo"
PACKAGE_DIR = "control_plane/sandbox"
# Keep campo_app/sandbox so guests staged before the rename to control_plane can
# upgrade in place; removing this fallback breaks pre-rename guests on startup.
PREVIOUS_DIR = "campo_app/sandbox"
LEGACY_DIR = "sandbox"

# A guest can keep running a staged release after the host checkout moves on.
# Try control_plane, then campo_app (pre-rename guests), then legacy sandbox;
# removing the campo_app branch breaks upgrades from sandboxes staged on campo_app.
RUN_HELPER = """\
set -eu
directory=control_plane/sandbox
package=control_plane.sandbox
if [ ! -f "$PYTHONPATH/$directory/__init__.py" ]; then
    directory=campo_app/sandbox
    package=campo_app.sandbox
fi
if [ ! -f "$PYTHONPATH/$directory/__init__.py" ]; then
    directory=sandbox
    package=sandbox
fi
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

    paths = [
        f"{directory}/{module}.py"
        for directory in (PACKAGE_DIR, PREVIOUS_DIR, LEGACY_DIR)
    ]
    found = (
        command(
            [
                "git",
                "ls-tree",
                "--full-tree",
                "--name-only",
                commit_sha(revision),
                "--",
                *paths,
            ],
            capture=True,
        )
        .decode()
        .splitlines()
    )
    for path in paths:
        if path in found:
            return path.rsplit("/", 1)[0]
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
