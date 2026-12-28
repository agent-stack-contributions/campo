"""Run the Data Science qualification checks as the worker that owns them.

The host sends only an operation name, a route URL and other public facts. Every
credential this module uses - the model key, the Paperclip key, the MLflow user -
comes from the worker's own profile, so a check can never borrow another worker's
access. Nothing here echoes command output or a credential back to the host.
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from collections.abc import Callable, Mapping
from importlib import import_module
from pathlib import Path
from typing import Any

if __package__:
    from qualification.data_science import probes

INPUTS = Path("/opt/files/inputs")
ARTIFACTS = Path("/data/artifacts")
TRACKING_URI = "http://mlflow:5000"
OUTPUTS = Path("/opt/files/outputs")
#: Campo gives every worker its own folder under the shared, sticky outputs root.
HOME = Path(os.environ.get("CAMPO_OUTPUT_HOME") or OUTPUTS / f"slot-{os.getuid()}")
#: The queue user writes each job result here; every worker can read it back.
QUEUED = OUTPUTS / f"queued-{os.getuid()}"
PROJECT = "project"
REPLAY = "replay"
DATASET = "dataset.json"
RUN_FILE = "run.json"
LOCK = "uv.lock"
PUEUE = "/etc/campo-pueue.yml"
GROUP = "cpu"
TRAIN = ["uv", "run", "--frozen", "python", "train.py"]
HOLD = ("python3", "-c", "import time; time.sleep(20)")
TRACKING = (
    "MLFLOW_TRACKING_URI",
    "MLFLOW_TRACKING_USERNAME",
    "MLFLOW_TRACKING_PASSWORD",
)
#: The queue user reads this worker's credentials from this file, never from argv.
ENV_FILE = "job.env"
#: Readable by the worker that wrote it and by the queue group, and by nobody else.
FILE_MODE = 0o640
#: The queue user's own group, which the sandbox also gives every worker.
QUEUE_GID = 11000
NEW_TASK = re.compile(r"\bid (\d+)")
TIMEOUT = 60


def profile(argument: str) -> dict[str, str]:
    """Read the worker's own profile file. The host never passes credentials."""
    values = import_module("dotenv").dotenv_values(
        Path(argument) / ".env", interpolate=False
    )
    return {key: value or "" for key, value in values.items()}


def attempt(
    args: list[str], *, cwd: Path | None = None, timeout: int = TIMEOUT
) -> tuple[bool, str]:
    """Run one fixed command as this worker and report its success and output."""
    done = subprocess.run(  # noqa: S603 -- fixed command lists, never model input
        args,
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
        timeout=timeout,
    )
    if done.returncode != 0:
        # Command output can quote private data, so never echo it.
        return False, ""
    return True, done.stdout


def shell(args: list[str], *, cwd: Path | None = None, timeout: int = TIMEOUT) -> str:
    """Run one fixed command and return its standard output, or fail."""
    done, output = attempt(args, cwd=cwd, timeout=timeout)
    if not done:
        raise RuntimeError("A worker command failed.")
    return output


def digest(path: Path, *, salt: bytes = b"") -> str:
    """Hash a file, or a copy of it with one byte flipped."""
    payload = path.read_bytes()
    if salt:
        payload = payload[:1] + salt + payload[2:]
    return hashlib.sha256(payload).hexdigest()


def flipped(path: Path) -> str:
    """The hash of the same lock file with its second byte changed."""
    return digest(path, salt=b"\x00" if path.read_bytes()[1:2] != b"\x00" else b"\x01")


def project_files(root: Path, files: dict[str, str]) -> None:
    """Lay out one training project inside the worker's own output folder."""
    root.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (root / name).write_text(text, encoding="utf-8")
    shutil.copyfile(INPUTS / DATASET, root / DATASET)


def workspace(name: str) -> Path:
    """The project this worker owns: the one it locked, or its own replay."""
    return HOME / name


def commit(root: Path, remote: str) -> str:
    """Commit the locked project and push it to the sandbox forge."""
    if not (root / ".git").exists():
        shell(["git", "init", "-b", "main"], cwd=root)
        shell(["git", "remote", "add", "origin", remote], cwd=root)
    shell(["git", "add", "-A"], cwd=root)
    shell(
        [
            "git",
            "-c",
            "user.name=Qualification",
            "-c",
            "user.email=qualification@campo.invalid",
            "commit",
            "-m",
            "Lock the training environment",
        ],
        cwd=root,
    )
    sha = shell(["git", "rev-parse", "HEAD"], cwd=root).strip()
    shell(["git", "push", "origin", "HEAD:main"], cwd=root, timeout=TIMEOUT * 5)
    return sha


def clone(remote: str, root: Path) -> None:
    """Fetch the committed project a teammate pushed, at the recorded lock."""
    shutil.rmtree(root, ignore_errors=True)
    shell(
        ["git", "clone", "--depth", "1", remote, str(root)],
        cwd=HOME,
        timeout=TIMEOUT * 5,
    )


def prepare(files: dict[str, str], remote: str) -> dict[str, Any]:
    """Acceptance step 4, first half: lock the environment and commit the lock."""
    root = workspace(PROJECT)
    project_files(root, files)
    shell(["uv", "lock"], cwd=root, timeout=TIMEOUT * 5)
    # The queue user reads this project but cannot write it, so resolve it here.
    shell(["uv", "sync", "--frozen"], cwd=root, timeout=TIMEOUT * 5)
    return {
        "uid": os.getuid(),
        "lock_sha256": digest(root / LOCK),
        "commit": commit(root, remote),
        "python_version": sys.version.split()[0],
    }


def state_of(row: dict[str, Any]) -> str:
    """The plain status a pueue task reports, whichever shape it uses."""
    value = row.get("status")
    if isinstance(value, dict):
        return next(iter(value), "Unknown")
    return str(value)


def queue_env() -> list[str]:
    """The paths the job needs, handed over on the command line.

    Tracking credentials do not travel here. A task keeps its environment and its
    command in the queue state, so every worker that can read the queue would read
    the password out of `pueue status --json`, and `pueue add` holds it in `/proc`
    for as long as the client runs. The path of the frozen environment is not
    private, so it stays on the command line where the job can pick it up.
    """
    return [f"UV_PROJECT_ENVIRONMENT={QUEUED / 'venv'}"]


def hand_over(env: Mapping[str, str]) -> Path:
    """Write this worker's tracking credentials where the queue user can read them.

    The job belongs to the queue user, so it needs the password in its own
    environment. The file sits in the result folder the job already writes to,
    and only the worker that wrote it and the queue group can read it.
    """
    target = QUEUED / ENV_FILE
    body = "".join(
        f"{key}={value}\n" for key in TRACKING if (value := env.get(key, ""))
    )
    target.write_text(body, encoding="utf-8")
    target.chmod(FILE_MODE)
    try:
        os.chown(target, -1, QUEUE_GID)
    except OSError:
        # The sandbox drops privileges, so only a privileged run can set the group.
        pass
    return target


def claim(out: Path) -> None:
    """Open the result folder to the queue group, and to nobody else.

    A world-writable sticky folder let any other worker plant a `run.json` before
    the job wrote one. The queue group is the only other user that has to write
    here, so group access replaces world access.
    """
    out.mkdir(parents=True, exist_ok=True)
    try:
        os.chown(out, -1, QUEUE_GID)
        out.chmod(0o2770)
    except OSError:
        # Without the group, the folder is still closed to everyone but its owner.
        out.chmod(0o770)


def job(command: list[str]) -> list[str]:
    """Wrap one command so it reads the credentials file before it starts."""
    body = f'set -a; . "{QUEUED / ENV_FILE}"; set +a; exec "$@"'
    return ["sh", "-c", body, str(QUEUED), *command, str(QUEUED)]


def add(command: list[str], root: Path, env: Mapping[str, str]) -> dict[str, Any]:
    """Put one job on the shared CPU queue and report its task id."""
    claim(QUEUED)
    hand_over(env)
    fixed = [
        "pueue",
        "-c",
        PUEUE,
        "add",
        "-g",
        GROUP,
        "--working-directory",
        str(root),
    ]
    served = [f"--env={pair}" for pair in queue_env()]
    done, text = attempt([*fixed, *served, "--", *job(command)], cwd=root)
    if not done:
        raise RuntimeError("The queue did not accept the job.")
    match = NEW_TASK.search(text)
    if match is None:
        raise RuntimeError("The queue did not report a task id.")
    return {"uid": os.getuid(), "job_id": int(match.group(1))}


def queue() -> dict[str, Any]:
    """The status of every task the queue knows, without any job arguments."""
    payload = json.loads(shell(["pueue", "-c", PUEUE, "status", "--json"]))
    return {
        str(job): {"status": state_of(row), "group": str(row.get("group", ""))}
        for job, row in payload.get("tasks", {}).items()
    }


def basic(env: dict[str, str]) -> dict[str, str]:
    """This worker's own tracking credentials as an HTTP header."""
    user, password = (
        env.get("MLFLOW_TRACKING_USERNAME", ""),
        env.get("MLFLOW_TRACKING_PASSWORD", ""),
    )
    if not user:
        return {}
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": "Basic " + token}


def recorded(env: dict[str, str], run_id: str) -> dict[str, Any]:
    """Ask the tracking server what it stored for one run."""
    base = env.get("MLFLOW_TRACKING_URI") or TRACKING_URI
    url = f"{base.rstrip('/')}/api/2.0/mlflow/runs/get?run_id={run_id}"
    request = urllib.request.Request(url, headers=basic(env))  # noqa: S310
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:  # noqa: S310
        return dict(json.loads(response.read())["run"])


def artifact(env: dict[str, str], uri: str, target: Path) -> str:
    """Fetch the artifact the server stored back into the worker's own folder."""
    base = env.get("MLFLOW_TRACKING_URI") or TRACKING_URI
    relative = uri.removeprefix(f"file://{ARTIFACTS}/")
    request = urllib.request.Request(  # noqa: S310 -- in-sandbox tracking server
        f"{base.rstrip('/')}/api/2.0/mlflow-artifacts/artifacts/{relative}",
        headers=basic(env),
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:  # noqa: S310
        target.write_bytes(response.read())
    return digest(target)


def metric_values(run: dict[str, Any]) -> dict[str, float]:
    """The finished metrics one tracking run carries."""
    return {
        str(item["key"]): float(item["value"])
        for item in run["data"].get("metrics", [])
    }


def training(env: dict[str, str], name: str = PROJECT) -> dict[str, Any]:
    """Acceptance steps 4 and 6: what the finished job recorded, and where."""
    root = workspace(name)
    report = json.loads((QUEUED / RUN_FILE).read_text(encoding="utf-8"))
    run_id = str(report["run_id"])
    stored = recorded(env, run_id)
    uri = str(stored["info"]["artifact_uri"])
    if not uri.startswith(f"file://{ARTIFACTS}/"):
        raise ValueError("The tracking server did not store the artifact itself.")
    copied = HOME / "artifact.json"
    return {
        "uid": os.getuid(),
        "lock_sha256": digest(root / LOCK),
        "commit": shell(["git", "rev-parse", "HEAD"], cwd=root).strip(),
        "output_path": str(copied),
        "output_sha256": artifact(env, uri, copied),
        "metrics": metric_values(stored),
        "experiment_id": str(stored["info"]["experiment_id"]),
        "run_id": run_id,
        "artifact_uri": uri,
        # The server has to own the artifact; this worker must not hold the volume.
        "on_volume": not ARTIFACTS.exists(),
        "python_version": str(report["python_version"]),
        "wall_seconds": float(report["wall_seconds"]),
    }


def replay(remote: str, env: Mapping[str, str]) -> dict[str, Any]:
    """Acceptance step 7, first half: sync the pushed lock and queue a replay."""
    root = workspace(REPLAY)
    clone(remote, root)
    return {
        "uid": os.getuid(),
        "synced": True,
        "job_id": add(list(TRAIN), root, env)["job_id"],
        "commit": shell(["git", "rev-parse", "HEAD"], cwd=root).strip(),
        "lock_sha256": digest(root / LOCK),
        "flipped_sha256": flipped(root / LOCK),
    }


def identity(_env: dict[str, str], _task: dict[str, Any]) -> Any:
    """Who this workload runs as."""
    return {"uid": os.getuid(), "user": getpass.getuser()}


def _research(env: dict[str, str], task: dict[str, Any]) -> Any:
    return probes.research(
        env, str(task.get("route") or ""), str(task.get("issue") or "")
    )


def _private(env: dict[str, str], task: dict[str, Any]) -> Any:
    return probes.private(env, str(task.get("route") or ""))


def _prepare(_env: dict[str, str], task: dict[str, Any]) -> Any:
    return prepare(task["files"], str(task["remote"]))


def _submit(env: dict[str, str], task: dict[str, Any]) -> Any:
    return add(list(task.get("command") or TRAIN), workspace(PROJECT), env)


def _hold(env: dict[str, str], _task: dict[str, Any]) -> Any:
    return add(list(HOLD), workspace(PROJECT), env)


def _queue(_env: dict[str, str], _task: dict[str, Any]) -> Any:
    return queue()


def _training(env: dict[str, str], task: dict[str, Any]) -> Any:
    return training(env, str(task.get("project") or PROJECT))


def _replay(env: dict[str, str], task: dict[str, Any]) -> Any:
    return replay(str(task["remote"]), env)


HANDLERS: dict[str, Callable[[dict[str, str], dict[str, Any]], Any]] = {
    "identity": identity,
    "research": _research,
    "private": _private,
    "prepare": _prepare,
    "submit": _submit,
    "hold": _hold,
    "queue": _queue,
    "training": _training,
    "replay": _replay,
}


def perform(env: dict[str, str], task: dict[str, Any]) -> Any:
    """Run the one operation the host asked for."""
    handler = HANDLERS.get(str(task.get("operation")))
    if handler is None:
        raise ValueError("Unknown worker operation.")
    return handler(env, task)


def main() -> None:
    try:
        if os.getuid() == 0:
            raise ValueError("The workload must run under a worker UID.")
        result = perform(profile(sys.argv[1]), json.load(sys.stdin))
        print(json.dumps(result, allow_nan=False))
    except Exception:
        sys.exit("Data science worker check failed.")


if __name__ == "__main__":
    main()
