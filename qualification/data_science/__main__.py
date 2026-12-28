"""Run the Data Science qualification on a disposable Campo Lima sandbox.

The operator supplies the facts the scenario cannot read from the sandbox by
itself: the model route to probe, the forge repository the lock file is
committed to, and the Paperclip issue the relay check reads. None of them
is a credential; every worker uses its own profile.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from control_plane.sandbox.host_command import command
from control_plane.sandbox.instance import Sandbox
from control_plane.sandbox.release import GUEST, ROOT
from qualification.data_science.scenario import (
    RESEARCHER,
    REVIEWER,
    SCIENTIST,
    QualificationError,
    require,
    run,
    shared_config,
)

SOURCE = Path(__file__).parent
NAME = "data-science-s8"
JOBS = "jobs"
ZONE_LINE = "PASS worker zone slot-"
MOUNT_LINE = "PASS worker mounts slot-"
HEALTHY = "PASS experiments mlflow service: healthy"
QUEUE_LINE = "PASS jobs queue length:"
ISOLATION = "mlflow unreachable from research"


def worker_source() -> str:
    """Bundle both modules for python -I -c without mounting the checkout."""
    probes = (SOURCE / "probes.py").read_text(encoding="utf-8")
    worker = (SOURCE / "worker.py").read_text(encoding="utf-8")
    return (
        "from types import ModuleType\n"
        "probes = ModuleType('probes')\n"
        f"exec({probes!r}, vars(probes))\n"
        f"exec({worker!r})\n"
    )


class Native:
    """Drive the real sandbox, guest commands and forge through Campo itself."""

    def __init__(self, lima: str, config: Path, facts: dict[str, str]) -> None:
        state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        home = (state / "campo").resolve()
        self.lab = Sandbox(lima, home, "campo-" + NAME, lima_home=home / "vm")
        self.config = config
        self.facts = facts

    def campo(self, action: str, *args: str, capture: bool = False) -> bytes:
        prefix = [sys.executable, str(ROOT / "campo"), "sandbox", action, NAME]
        return command([*prefix, *args], capture=capture)

    def apply(self, evidence: Path) -> None:
        """Create the qualification sandbox with both shared folders attached."""
        config = shared_config(self.config, evidence)
        files = (self.lab.state, self.lab.pending, self.lab.template)
        require(
            not any(os.path.lexists(path) for path in files)
            and self.lab.instance_status() is None,
            "Refusing to use an existing qualification sandbox.",
        )
        self.campo("preflight", str(config))
        self.campo("apply", str(config))

    def doctor(self) -> None:
        roster = self.hire()
        report = self.campo("doctor", capture=True).decode()
        print(report, end="")
        check_doctor(roster, report)

    def hire(self) -> list[dict[str, Any]]:
        """The applied fixture hires its peers through the agent-hires endpoint."""
        listing: list[dict[str, Any]] = json.loads(
            self.campo("staff", "list", "--json", capture=True)
        )
        return listing

    def restart_queue(self) -> None:
        """Restart the queue service, the way an operator would, and recheck it."""
        labels = [
            "--filter=label=com.docker.compose.project=campo-sandbox-paperclip",
            f"--filter=label=com.docker.compose.service={JOBS}",
        ]
        ids = (
            self.lab.guest("docker", "ps", "-q", *labels, capture=True).decode().split()
        )
        require(bool(ids), "The sandbox has no queue service to restart.")
        self.lab.guest("docker", "restart", *ids, capture=True)

    def worker(self, identity: str, operation: str, **fields: Any) -> Any:
        packet = {
            "identity": identity,
            "source": worker_source(),
            "task": {"operation": operation, **self.facts, **fields},
        }
        output = self.lab.guest(
            "env",
            f"PYTHONPATH={self.lab.source(self.lab.read())}",
            f"CAMPO_GUEST_HOME={GUEST}",
            "python3",
            "-c",
            (SOURCE / "guest.py").read_text(encoding="utf-8"),
            capture=True,
            data=json.dumps(packet).encode(),
        )
        return json.loads(output)


def check_doctor(roster: list[dict[str, Any]], report: str) -> None:
    """Refuse a sandbox whose zone, mount, queue or tracking checks disagree."""
    ready = {row["identity"]: row for row in roster if row["state"] == "ready"}
    require(
        {RESEARCHER, SCIENTIST, REVIEWER} <= ready.keys(),
        "All three qualification workers must be ready.",
    )
    lines = report.splitlines()
    require(
        not any(line.startswith("FAIL ") for line in lines),
        "Doctor reported a failure in the qualification sandbox.",
    )
    zones = [line for line in lines if line.startswith(ZONE_LINE)]
    require(len(zones) == 3, "Doctor has to place all three workers in a zone.")
    require(
        sum("(research, UID " in line for line in zones) == 1,
        "Exactly one worker belongs to the research zone.",
    )
    require(
        sum("(private, UID " in line for line in zones) == 2,
        "The other two workers belong to the private zone.",
    )
    require(
        len([line for line in lines if line.startswith(MOUNT_LINE)]) == 3,
        "Doctor has to check the mounts of all three workers.",
    )
    for prefix in (HEALTHY, QUEUE_LINE):
        require(
            any(line.startswith(prefix) for line in lines),
            "Doctor did not report a healthy queue and tracking server.",
        )
    require(
        any(
            line.startswith("PASS experiments slot-") and ISOLATION in line
            for line in lines
        ),
        "Doctor has to prove the research worker cannot reach MLflow.",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--route", required=True, help="the model route to probe")
    parser.add_argument("--remote", required=True, help="the forge repository URL")
    parser.add_argument(
        "--issue",
        required=True,
        help="the Paperclip issue ID for the read-only comments check",
    )
    parser.add_argument("--evidence", required=True, type=Path)
    args = parser.parse_args()
    lima = shutil.which("limactl")
    if lima is None:
        parser.error("Install Lima and QEMU before running native qualification.")
    facts = {"route": args.route, "remote": args.remote, "issue": args.issue}
    try:
        config = args.config.resolve(strict=True)
        args.evidence.mkdir(mode=0o700)
        run(
            Native(lima, config, facts),
            facts,
            args.evidence,
            args.evidence / "workspace",
        )
    except QualificationError as error:
        sys.exit(str(error))
    except (
        OSError,
        EOFError,
        KeyError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
    ):
        sys.exit(
            "Qualification did not finish. Check the sandbox and forge; do not reuse a spent sandbox."
        )


if __name__ == "__main__":
    main()
