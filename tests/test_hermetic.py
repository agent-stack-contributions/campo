"""Hold the hermetic process environment to its promise (CAM-68)."""

import os
import sys
from pathlib import Path

from tests.conftest import SYSTEM_TOOLS


def test_the_ambient_path_is_not_inherited(tmp_path, monkeypatch, hermetic):
    """A tool only the ambient PATH knows is invisible to the child."""
    ambient = tmp_path / "ambient"
    ambient.mkdir()
    env_read = ambient / "campo-probe-tool"
    env_read.write_text("#!/bin/sh\necho ambient\n")
    env_read.chmod(0o755)
    monkeypatch.setenv("PATH", str(ambient))

    result = hermetic.run(["/bin/sh", "-c", "campo-probe-tool"])

    assert result.returncode == 127
    assert "not found" in result.stderr


def test_home_and_scratch_stay_inside_the_test(tmp_path, monkeypatch, hermetic):
    """An unwritable ambient HOME or TMPDIR cannot break the child."""
    unwritable = tmp_path / "read-only"
    unwritable.mkdir()
    unwritable.chmod(0o500)
    monkeypatch.setenv("HOME", str(unwritable))
    monkeypatch.setenv("TMPDIR", str(unwritable))
    monkeypatch.setenv("XDG_STATE_HOME", str(unwritable))
    try:
        result = hermetic.run(
            [
                "/bin/sh",
                "-c",
                'mkdir "$HOME/scratch" && echo "$HOME" > "$HOME/scratch/home"',
            ]
        )
    finally:
        unwritable.chmod(0o700)

    assert result.returncode == 0, result.stderr
    assert (hermetic.root / "home/scratch/home").read_text().strip() == str(
        hermetic.root / "home"
    )


def test_a_child_can_open_a_socket_in_its_temporary_folder_despite_a_long_test_name(
    hermetic,
):
    """Ansible does this at startup, and macOS limits the length of the path."""
    result = hermetic.run(
        [
            sys.executable,
            "-c",
            "from multiprocessing.connection import Listener;"
            "print(Listener(family='AF_UNIX').address)",
        ]
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(hermetic.env()["TMPDIR"])


def test_a_stub_records_every_call_it_serves(tmp_path, hermetic):
    """The fixture can prove the stub ran instead of a host tool."""
    hermetic.tool("docker", 'case "$1" in ps) echo container ;; esac')
    hermetic.env()
    Path(hermetic.calls).touch()

    hermetic.run(["/bin/sh", "-c", "docker ps -aq"])
    hermetic.run(["docker", "inspect", "container"])

    assert hermetic.invoked("docker") == ["ps -aq", "inspect container"]


def test_the_environment_is_closed_and_complete(tmp_path, hermetic):
    """PATH is the stub directory plus the host core utilities, nothing else."""
    environment = hermetic.env()

    assert environment["PATH"].split(os.pathsep) == [
        str(hermetic.bin),
        *SYSTEM_TOOLS.split(":"),
    ]
    assert environment["HOME"] == str(tmp_path / "home")
    assert set(environment) == {
        "PATH",
        "HOME",
        "TMPDIR",
        "ANSIBLE_LOCAL_TEMP",
        "ANSIBLE_REMOTE_TEMP",
        "XDG_CONFIG_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "PYTHONDONTWRITEBYTECODE",
        "HERMETIC_CALLS",
    }
