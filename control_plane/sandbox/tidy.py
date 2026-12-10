"""Remove what a finished sandbox apply no longer needs.

Every upgrade stages a release in the guest, loads new images and builds the Hermes
adapter image. Without this step, superseded releases, untagged images and build
cache stay behind and filled the reference sandbox's disk.
"""

import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from control_plane.sandbox.diagnostics import RELEASES

if TYPE_CHECKING:
    from control_plane.sandbox.cli import Sandbox

# Keep the applied release and any release a container still mounts. Older releases
# are not needed to undo an upgrade: its recovery snapshot holds the whole guest.
# Campo owns the guest's Docker engine, so untagged images and build cache are its own.
REMOVE_SUPERSEDED = r"""
applied="$1"
mounted=$(docker ps -aq | xargs -r docker inspect --format '{{range .Mounts}}{{.Source}} {{end}}' \
    | tr ' ' '\n')
for path in "$2"/*/; do
    release=$(basename "$path")
    [ "$release" = "$applied" ] && continue
    if printf '%s\n' "$mounted" | grep -q "/releases/$release/"; then
        continue
    fi
    rm -rf --one-file-system "$path"
    echo "$release"
done
docker image prune --force >/dev/null
docker builder prune --all --force >/dev/null
"""


def after_apply(lab: "Sandbox", target: dict[str, Any], bundle: str | None) -> None:
    """Remove superseded guest files and the host bundle this apply consumed.

    A failure here leaves the applied sandbox as it is and only reports what stayed.
    """
    if bundle:
        Path(bundle).unlink(missing_ok=True)
    applied = Path(lab.source(target)).parent.name
    try:
        removed = lab.guest(
            "sudo", "sh", "-c", REMOVE_SUPERSEDED, "sh", applied, RELEASES, capture=True
        ).split()
    except (OSError, subprocess.SubprocessError, RuntimeError) as failure:
        print(f"Could not remove superseded sandbox files: {failure}", flush=True)
        return
    if removed:
        print(f"Removed {len(removed)} superseded sandbox release(s).", flush=True)
