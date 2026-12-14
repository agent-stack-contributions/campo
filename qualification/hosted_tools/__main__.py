"""Run hosted tool qualification on a disposable Campo Lima sandbox."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from decimal import Decimal, DecimalException
from pathlib import Path
from typing import Any

from control_plane.sandbox.host_command import command
from control_plane.sandbox.instance import Sandbox
from control_plane.sandbox.release import GUEST, ROOT
from qualification.hosted_tools.scenario import QualificationError, require, run

SOURCE = Path(__file__).parent
NAME = "hosted-tools-s7"
GRANTED = "granted settings and route checks passed"
UNGRANTED = "no tool variables; ungranted HTTP routes refused access"


class Native:
    def __init__(self, lima: str, config: Path) -> None:
        state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        home = (state / "campo").resolve()
        self.lab = Sandbox(lima, home, "campo-" + NAME, lima_home=home / "vm")
        self.config = config
        self.created: str | None = None

    def campo(self, action: str, *args: str, capture: bool = False) -> bytes:
        prefix = [sys.executable, str(ROOT / "campo"), "sandbox", action, NAME]
        return command([*prefix, *args], capture=capture)

    def apply(self) -> None:
        files = (self.lab.state, self.lab.pending, self.lab.template)
        require(
            not any(os.path.lexists(path) for path in files)
            and self.lab.instance_status() is None,
            "Refusing to use an existing qualification sandbox.",
        )
        self.campo("preflight", str(self.config))
        self.campo("apply", str(self.config))
        self.created = str(self.lab.read()["instance_id"])

    def doctor(self) -> None:
        roster = json.loads(self.campo("staff", "list", "--json", capture=True))
        report = self.campo("doctor", capture=True).decode()
        print(report, end="")
        check_doctor(roster, report)

    def reset(self) -> None:
        require(
            self.created is not None and self.lab.read()["instance_id"] == self.created,
            "Refusing to delete a sandbox this run did not create.",
        )
        previous = self.created
        self.campo("destroy", "--yes")
        self.apply()
        require(self.created != previous, "Reset must create a new sandbox instance.")

    def worker(self, identity: str, operation: str, **fields: Any) -> Any:
        packet = {
            "identity": identity,
            "source": (SOURCE / "worker.py").read_text(),
            "task": {"operation": operation, **fields},
        }
        output = self.lab.guest(
            "env",
            f"PYTHONPATH={self.lab.source(self.lab.read())}",
            f"CAMPO_GUEST_HOME={GUEST}",
            "python3",
            "-c",
            (SOURCE / "guest.py").read_text(),
            capture=True,
            data=json.dumps(packet).encode(),
        )
        return json.loads(output)


def check_doctor(roster: list[dict[str, Any]], report: str) -> None:
    ready = {row["identity"]: row["id"] for row in roster if row["state"] == "ready"}
    require(
        {"engineer", "observer"} <= ready.keys(), "Both fixture workers must be ready."
    )
    expected = {
        f"PASS hosted-tools standing lead: {GRANTED}",
        f"PASS hosted-tools worker {ready['engineer']}: {GRANTED}",
        f"PASS hosted-tools worker {ready['observer']}: {UNGRANTED}",
    }
    require(
        expected <= set(report.splitlines()),
        "Doctor did not verify both grants and the ungranted worker.",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--request-max-usd", required=True, type=Decimal)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument(
        "--allow-reset",
        required=True,
        action="store_true",
        help="allow deleting only the sandbox created by this run",
    )
    args = parser.parse_args()
    lima = shutil.which("limactl")
    if lima is None:
        parser.error("Install Lima and QEMU before running native qualification.")
    maximum = args.request_max_usd
    # Bounds real qualification spend and the 2x team ceiling to cents per run;
    # raising increases real spend, while lowering blocks pricier test models.
    if not maximum.is_finite() or not 0 < maximum < Decimal("0.10"):
        parser.error("Use a positive per-request maximum below 0.10 USD.")
    try:
        config = args.config.resolve(strict=True)
        args.evidence.mkdir(mode=0o700)
        run(Native(lima, config), maximum, args.evidence)
    except QualificationError as error:
        sys.exit(str(error))
    except (
        OSError,
        EOFError,
        DecimalException,
        KeyError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
    ):
        sys.exit(
            "Qualification did not finish. Check sandbox and gateway status; do not reuse a spent team."
        )


if __name__ == "__main__":
    main()
