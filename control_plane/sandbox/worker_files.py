"""Check the outputs folder the way each worker meets it.

Every worker runs as its own user ID, so the operator's write probe in
`file_checks` cannot show that a hired engineer can write. Doctor therefore
runs one short shell script inside each running worker, as that worker's user.

The layout it proves (docs/sandbox.md#share-files-between-workers): the
outputs folder keeps mode 1777, and each worker writes in its own folder named
by `CAMPO_OUTPUT_HOME`. Every worker can read every other worker's folder.
A worker never writes into a teammate's folder; it copies what it needs into
its own. Each worker creates its folder on first use, so the folder belongs to
that worker's user without Campo knowing the user ID.
"""

import subprocess
from pathlib import Path

from control_plane.sandbox import doctor_worker, team, vault
from control_plane.sandbox.doctor_result import Result
from control_plane.sandbox.services import container, docker

# Runs as the worker. It creates the worker's folder, proves a write there and
# names any teammate folder it cannot read. The probe name matches file_checks.
PROBE_SCRIPT = r"""
set -u
home=${CAMPO_OUTPUT_HOME:?this worker has no CAMPO_OUTPUT_HOME}
root=${CAMPO_OUTPUTS:?this worker has no CAMPO_OUTPUTS}
mkdir -p "$home" || exit 3
probe="$home/.campo-doctor"
if ! (: > "$probe") 2>/dev/null; then
  echo "cannot write $home"
  exit 4
fi
rm -f "$probe"
status=0
for folder in "$root"/*/; do
  [ -d "$folder" ] || continue
  if ! ls "$folder" >/dev/null 2>&1; then
    echo "cannot read $folder"
    status=5
  fi
done
exit $status
"""


def workers(private: Path) -> list[tuple[str, str, str]]:
    """Name, Compose project and service of every worker that shares outputs."""
    from control_plane.sandbox.install import PROFILE

    return [(vault.LEAD_OUTPUTS, "hermes", PROFILE)] + [
        (worker, "paperclip", worker) for worker in team.workers(private)
    ]


def probe(project: str, service: str) -> str | None:
    """Run the probe as the worker's own user; return the problem, or None."""
    try:
        docker(
            "exec",
            # The image remaps its `hermes` user to the worker's UID at start,
            # so the name always means this worker.
            "--user",
            "hermes",
            container(project, service),
            "sh",
            "-c",
            PROBE_SCRIPT,
            reason=True,
            timeout=30,
        )
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        return str(error)
    return None


def results(files: dict[str, object], private: Path) -> list[Result]:
    """One result per worker when the sandbox shares an outputs folder."""
    if not files.get("outputs"):
        return []
    found = []
    for name, project, service in workers(private):
        uid = int(service.removeprefix("slot-")) if project == "paperclip" else None
        with doctor_worker.checking(private, uid) as reason:
            if reason:
                found.append(
                    doctor_worker.unavailable("files outputs", f"as {name}", reason)
                )
                continue
            problem = probe(project, service)
        found.append(
            Result(
                "files outputs",
                f"as {name}",
                False,
                problem,
                "Run ./campo sandbox apply again so the worker gets "
                "CAMPO_OUTPUT_HOME. If a teammate folder is unreadable, run "
                "chmod o+rx on it.",
            )
            if problem
            else Result(
                "files outputs",
                f"as {name}",
                True,
                "writes its own folder and reads its teammates'",
            )
        )
    return found
