"""Check which jobs survive when Hermes closes an idle Codex session."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.conftest import Hermetic
from tests.contracts.test_hermes_runs import patched, source

__all__ = ["source"]

PROBE = Path(__file__).with_name("hermes_detached_jobs_probe.py")
FAKE = Path(__file__).with_name("hermes_detached_jobs_codex.py")

# The probe takes about 5 seconds. 90 leaves room for slow imports and for the probe's
# own limits, which name the step that failed. Too short, and a slow start is killed
# without that message. After a change, retest a slow start and the forced timeout below.
PROBE_SECONDS = 90
# Jobs must outlast the probe: one that ended early would look as if Hermes stopped it.
# They must still end, because a timeout kills the probe before it can clean up.
JOB_SECONDS = PROBE_SECONDS + 30


@pytest.mark.parametrize("variant", ["baseline", "managed"])
@pytest.mark.parametrize("trigger", ["shutdown", "idle"])
def test_only_unmarked_job_outside_the_tree_survives_close(
    hermetic: Hermetic, source: Path, variant: str, trigger: str
) -> None:
    target = patched(hermetic, source, variant)
    result = hermetic.run(
        [
            str(source / ".venv/bin/python"),
            # -I keeps this folder, PYTHON* variables and user packages off the import
            # path, so the probe tests the patched tree. It also ignores the harness's
            # PYTHONDONTWRITEBYTECODE, so -B is needed: unpatched folders are links, and
            # bytecode would be written into the shared Hermes source. After a change,
            # retest with a decoy module on PYTHONPATH and look for new .pyc files there.
            "-I",
            "-B",
            str(PROBE),
            str(target),
            str(hermetic.root / "jobs-work"),
            trigger,
        ],
        env={
            "HERMES_HOME": str(hermetic.root / "home"),
            "JOB_SECONDS": str(JOB_SECONDS),
        },
        timeout=PROBE_SECONDS,
    )
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout.splitlines()[-1])
    # A finished turn leaves the session, and so every job, running.
    assert set(seen["after_turn"].values()) == {True}
    assert seen["in_tree"] == {
        "child": True,
        "unmarked_child": True,
        "detached": False,
        "unmarked_detached": False,
    }
    assert seen["after_close"] == {
        "child": False,
        "unmarked_child": False,
        "detached": False,
        "unmarked_detached": True,
    }


@pytest.mark.skipif(sys.platform != "linux", reason="needs setsid and /proc")
def test_jobs_end_by_themselves_after_a_forced_timeout(hermetic: Hermetic) -> None:
    """Kill the fake Codex after it detaches its jobs, so nothing cleans them up."""
    # Short versions of the limits above: 5 seconds to start the jobs, and a job
    # lifetime long enough that all four are still running when the timeout hits.
    limit, lifetime = 5, 12
    jobs = hermetic.root / "codex/jobs"

    def running() -> set[str]:
        """Names of live jobs. Matching the command rules out reused PIDs and zombies."""
        names = set()
        for path in jobs.glob("*"):
            try:
                command = Path(f"/proc/{path.read_text()}/cmdline").read_bytes()
            except OSError:
                continue
            if str(path).encode() in command.split(b"\0"):
                names.add(path.name)
        return names

    reader, writer = os.pipe()
    try:
        os.write(writer, b'{"id": 1, "method": "turn/start"}\n')
        # The open pipe keeps the fake waiting for more input until it is killed.
        with pytest.raises(subprocess.TimeoutExpired):
            subprocess.run(  # noqa: S603 -- fixed fake app server
                [sys.executable, "-I", "-B", str(FAKE)],
                env=hermetic.env(
                    CODEX_HOME=str(jobs.parent),
                    HERMES_CODEX_SESSION_MARKER="forced-timeout",
                    JOB_SECONDS=str(lifetime),
                ),
                stdin=reader,
                capture_output=True,
                timeout=limit,
                check=False,
            )
    finally:
        os.close(reader)
        os.close(writer)
    assert running() == {"child", "unmarked_child", "detached", "unmarked_detached"}
    # Every job had started by now, so all must end within one lifetime. The extra
    # 5 seconds are for a busy worker.
    deadline = time.monotonic() + lifetime + 5
    while running() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert running() == set()
