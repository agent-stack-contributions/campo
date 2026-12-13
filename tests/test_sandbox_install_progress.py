"""Exercise the journal and concurrent readback without starting Lima or Docker."""

import builtins
import fcntl
import json
import stat
import subprocess
import sys
from threading import Event

import pytest

from control_plane.sandbox import cli, install, install_progress


def test_step_atomically_replaces_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    journal = tmp_path / install_progress.JOURNAL
    with install.step(install.STEPS[0], "Preparing guest"):
        assert json.loads(journal.read_text()) == {
            "step": "prepare",
            "detail": "Preparing guest",
            "state": "running",
        }
        assert stat.S_IMODE(journal.stat().st_mode) == 0o600
        previous = journal.open()
    with previous:
        # An already-open reader still sees its complete old version after replacement.
        assert json.load(previous)["state"] == "running"
    assert json.loads(journal.read_text())["state"] == "completed"
    with (
        pytest.raises(RuntimeError, match="test failure"),
        install.step("guest-tools", "Tools"),
    ):
        raise RuntimeError("test failure")
    assert json.loads(journal.read_text()) == {
        "step": "guest-tools",
        "detail": "Tools",
        "state": "failed",
    }
    assert set(tmp_path.iterdir()) == {journal}


def test_status_reports_active_then_interrupted_and_respects_installed(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    monkeypatch.setattr(sys, "argv", ["install", "--status"])
    monkeypatch.setattr(install, "run", lambda *a, **kw: "forgejo: Up")
    # A leftover running record is what a hard kill leaves behind.
    (tmp_path / install_progress.JOURNAL).write_text(
        json.dumps({"step": "services", "state": "running"})
    )
    with install_progress.installing(tmp_path):
        install.cli()
    assert capsys.readouterr().out.splitlines() == [
        "Setup is still in progress.",
        "Last install step: services (running)",
    ]
    install.cli()
    interrupted = capsys.readouterr().out
    assert "not in progress" in interrupted
    assert "Last install step: services (interrupted)" in interrupted
    (tmp_path / "installed").touch()
    install.cli()
    assert capsys.readouterr().out == "forgejo: Up\n"


def test_heartbeat_during_quiet_subprocess(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    monkeypatch.setattr(install_progress, "HEARTBEAT_SECONDS", 0.01)
    repeated = Event()
    beats = []

    def observe(line, *, flush):
        assert flush
        builtins.print(line, flush=flush)
        if "still running" in line:
            beats.append(line)
            if len(beats) == 2:
                repeated.set()

    monkeypatch.setattr(install_progress, "print", observe, raising=False)
    with install.step("runtime-images", "Building images"):
        # With an empty pipe, cat stays quiet until the writer closes it.
        with subprocess.Popen(["/bin/cat"], stdin=subprocess.PIPE) as process:
            try:
                assert repeated.wait(timeout=5)
                assert process.poll() is None
            finally:
                assert process.stdin is not None
                process.stdin.close()
            assert process.wait(timeout=5) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "Install [3/7] runtime-images: Building images"
    assert lines[1:-1] == beats
    assert lines[-1] == "Install [3/7] runtime-images: completed"
    assert all(line.isprintable() for line in lines)


def test_host_status_reads_pending_install_while_apply_holds_lock(tmp_path, hermetic):
    home = tmp_path / "campo"
    home.mkdir()
    sha = "a" * 40
    (home / "campo-dev.pending.json").write_text(
        json.dumps(
            {
                "mode": "install",
                "target": {
                    "revision": sha,
                    "source": f"/home/campo.guest/releases/{sha}/source",
                },
            }
        )
    )
    hermetic.tool(
        "limactl",
        'case "$1" in\n'
        'list) echo \'{"name":"campo-dev","status":"Running"}\' ;;\n'
        f'shell) case "$*" in *"/releases/{sha}/source"*) ;; *) exit 2 ;; esac; '
        'case "$*" in *" check install") ;; *" install --status") '
        'printf "%s\\n" "Last install step: services (running)" ;; *) exit 3 ;; esac ;;\n'
        "*) exit 4 ;;\nesac\n",
    )
    with (home / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        finished = hermetic.run(
            [sys.executable, str(cli.REPO / "campo"), "sandbox", "status", "dev"],
            env={"XDG_STATE_HOME": str(tmp_path)},
            timeout=10,
        )
    assert finished.returncode == 0, finished.stderr
    assert "Unfinished apply: install" in finished.stdout
    assert "Last install step: services (running)" in finished.stdout
    assert not (home / "campo-dev.json").exists()
