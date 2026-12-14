"""Read private queue and CPU counters without exposing job commands or logs."""

import json
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Any

from control_plane.sandbox import compute
from control_plane.sandbox.doctor_result import Result
from control_plane.sandbox.services import container, docker


def queued(payload: dict[str, Any]) -> int:
    def waiting(status: object) -> bool:
        return status == "Queued" or (isinstance(status, dict) and "Queued" in status)

    return sum(waiting(item["status"]) for item in payload["tasks"].values())


def throttled(text: str) -> int:
    for line in text.splitlines():
        field, _, value = line.partition(" ")
        if field == "throttled_usec":
            return int(value)
    raise ValueError("Missing cgroup v2 CPU throttling counter")


def results(private: Path) -> list[Result]:
    if not compute.active_services(private):
        return []
    try:
        target = container("paperclip", compute.SERVICE)
        status = docker(
            "exec", target, "pueue", "-c", compute.CONFIG, "status", "--json", timeout=8
        )
        count = queued(json.loads(status))
    except (
        OSError,
        ValueError,
        RuntimeError,
        AttributeError,
        KeyError,
        TypeError,
        TimeoutExpired,
    ):
        return [
            Result(
                "jobs",
                "queue length",
                False,
                "queue length unavailable",
                "Check the jobs service.",
            )
        ]
    report = [Result("jobs", "queue length", True, f"{count} queued")]
    try:
        total = throttled(
            docker("exec", target, "cat", "/sys/fs/cgroup/cpu.stat", timeout=8)
        )
    except (OSError, ValueError, RuntimeError, TimeoutExpired):
        report.append(
            Result(
                "jobs",
                "throttled_usec",
                False,
                "CPU counter unavailable",
                "Check that Docker uses cgroup v2.",
            )
        )
    else:
        report.append(Result("jobs", "throttled_usec", True, str(total)))
    return report
