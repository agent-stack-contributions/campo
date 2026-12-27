"""Check that a finished apply removes what the sandbox no longer needs."""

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
    monkeypatch.setattr(lifecycle, "shutdown_for_snapshot", lambda _lab: None)
    monkeypatch.setattr(
        "control_plane.sandbox.update_idle.probe", lambda *_args, **_kwargs: None
    )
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
def test_cleanup_script_keeps_the_applied_and_mounted_releases(tmp_path, hermetic):
    releases = tmp_path / "releases"
    for name in ("applied", "mounted", "superseded"):
        (releases / name / "source").mkdir(parents=True)
    # A fake engine: one container that mounts the "mounted" release.
    hermetic.tool(
        "docker",
        'case "$1" in\n'
        "  ps) echo container ;;\n"
        f"  inspect) echo '{releases}/mounted/source/compose.yml' ;;\n"
        "esac",
    )
    result = hermetic.run(
        ["/bin/sh", "-c", tidy.REMOVE_SUPERSEDED, "sh", "applied", str(releases)]
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["superseded"]
    assert sorted(path.name for path in releases.iterdir()) == ["applied", "mounted"]
    # The guest's engine stub answered, so no host `docker` was involved.
    assert hermetic.invoked("docker")[:2] == [
        "ps -aq",
        "inspect --format {{range .Mounts}}{{.Source}} {{end}} container",
    ]
