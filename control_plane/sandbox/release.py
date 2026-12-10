"""Find sandbox helpers in the selected Campo source tree."""

from pathlib import Path

from control_plane.sandbox.settings import revision as commit_sha

ROOT = Path(__file__).resolve().parents[2]
GUEST = "/home/campo.guest/.local/share/campo"
PACKAGE_DIR = "control_plane/sandbox"
PREVIOUS_DIR = "campo_app/sandbox"
LEGACY_DIR = "sandbox"

# A guest can keep running a staged release after the host checkout moves on.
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
    from control_plane.sandbox.cli import command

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
