"""Check that a finished apply removes what the sandbox no longer needs."""

import os
import subprocess
import sys

import pytest

from control_plane.sandbox import cli, diagnostics, lifecycle, settings, tidy, upgrade

OLD = "a" * 40
NEW = "b" * 40


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    sandbox = cli.Sandbox("unused-lima", tmp_path, "campo-test")
    for name in ("boot", "check_ready", "validate_revision", "stage_source", "urls"):
        monkeypatch.setattr(sandbox, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(sandbox, "shutdown_for_snapshot", lambda: None)
    monkeypatch.setattr(sandbox, "instance_status", lambda: "Running")
    monkeypatch.setattr(sandbox, "run", lambda *args, **kwargs: b"")
    monkeypatch.setattr(sandbox, "manage", lambda *args, **kwargs: b"")
    return sandbox


def test_successful_upgrade_removes_its_bundle_and_superseded_releases(
    lab, tmp_path, monkeypatch, capsys
):
    settings.atomic_json(
        lab.state,
        {"revision": OLD, "instance_id": "stable", "ports": {"forgejo": 3300}},
    )
    archive = tmp_path / "bundles" / "fingerprint.tar"
    archive.parent.mkdir()
    archive.write_bytes(b"images")
    monkeypatch.setattr(upgrade, "inputs", lambda _lab, _target: archive)
    sent: list[tuple[str, ...]] = []

    def guest(*args, capture=False):
        sent.append(args)
        return f"{OLD}\n".encode()

    monkeypatch.setattr(lab, "guest", guest)
    target = tmp_path / "target.yaml"
    target.write_text(f'revision: "{NEW}"\n')
    lifecycle.apply(lab, target)
    assert lab.read()["revision"] == NEW
    assert not archive.exists()
    assert sent[-1][-2:] == (NEW, diagnostics.RELEASES)
    assert "Removed 1 superseded sandbox release" in capsys.readouterr().out


def test_cleanup_failure_keeps_the_applied_sandbox(lab, monkeypatch, capsys):
    def guest(*_args, capture=False):
        raise subprocess.CalledProcessError(1, "limactl")

    monkeypatch.setattr(lab, "guest", guest)
    tidy.after_apply(lab, {"revision": NEW}, None)
    assert "Could not remove superseded" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform != "linux", reason="the guest runs GNU rm")
def test_cleanup_script_keeps_the_applied_and_mounted_releases(tmp_path):
    releases = tmp_path / "releases"
    for name in ("applied", "mounted", "superseded"):
        (releases / name / "source").mkdir(parents=True)
    tools = tmp_path / "bin"
    tools.mkdir()
    docker = tools / "docker"
    # A fake engine: one container that mounts the "mounted" release.
    docker.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  ps) echo container ;;\n"
        f"  inspect) echo '{releases}/mounted/source/compose.yml' ;;\n"
        "esac\n"
    )
    docker.chmod(0o755)
    result = subprocess.run(  # noqa: S603 -- runs the tracked script against a local Docker stub
        ["/bin/sh", "-c", tidy.REMOVE_SUPERSEDED, "sh", "applied", str(releases)],
        capture_output=True,
        check=True,
        env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"},
    )
    assert result.stdout.split() == [b"superseded"]
    assert sorted(path.name for path in releases.iterdir()) == ["applied", "mounted"]
