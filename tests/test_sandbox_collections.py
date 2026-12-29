"""Keep pinned Ansible collections available across sandbox builds."""

import hashlib
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from control_plane.sandbox import install, install_collections, upgrade


def test_two_outages_then_offline_reuse_and_pin_change(guest, monkeypatch):
    pins = install.ROOT / "requirements.yml"
    pins.write_text("first revision")
    waits: list[int] = []
    monkeypatch.setattr(
        "control_plane.sandbox.install_collections.time.sleep", waits.append
    )
    downloads = []
    installs = []

    def run(*args, cwd=None):
        if args[2] == "download":
            assert "--no-deps" in args
            stage = Path(args[-1])
            downloads.append(stage)
            (stage / "requirements.yml").write_text(pins.read_text())
            if len(downloads) <= 2:
                raise subprocess.CalledProcessError(1, args, stderr="503")
        else:
            assert args[2] == "install"
            assert "--offline" in args
            assert "--force" in args
            installs.append((cwd / "requirements.yml").read_text())

    monkeypatch.setattr(install, "run", run)
    install_collections.install_collections("galaxy")
    assert waits == [2, 4]
    assert not any(path.exists() for path in downloads)
    install_collections.install_collections("galaxy")
    assert len(downloads) == 3
    pins.write_text("second revision")
    install_collections.install_collections("galaxy")
    assert len(downloads) == 4
    assert installs == ["first revision", "first revision", "second revision"]


@pytest.mark.parametrize("fail_install", [False, True])
def test_failure_never_publishes_partial_archives(guest, monkeypatch, fail_install):
    (install.ROOT / "requirements.yml").write_text("revision")
    failure = subprocess.CalledProcessError(1, "galaxy")
    run = Mock(side_effect=[None, failure] if fail_install else failure)
    monkeypatch.setattr(install, "run", run)
    monkeypatch.setattr("control_plane.sandbox.install_collections.time.sleep", Mock())
    with pytest.raises(subprocess.CalledProcessError):
        install_collections.install_collections("galaxy")
    assert run.call_count == (2 if fail_install else 3)
    assert not list((guest / "collection-archives").iterdir())


def test_damaged_archive_does_not_block_older_target(tmp_path, monkeypatch):
    pins = b"older target"
    key = hashlib.sha256(pins).hexdigest()
    (tmp_path / f"collections-{key}.tar").write_bytes(b"truncated")
    monkeypatch.setattr(upgrade, "command", Mock(return_value=pins))
    monkeypatch.setattr(upgrade, "GUEST", str(tmp_path))
    builder = Mock()

    def guest(*args, data=None, capture=False):
        return subprocess.run(  # noqa: S603 -- fixed builder commands in tmp_path
            args, input=data, capture_output=capture, check=True
        ).stdout

    builder.guest.side_effect = guest
    # Older releases finish preparation without writing any collection archives.
    upgrade.prepare_dependencies(
        builder, "old", tmp_path / "bundle.tar", tmp_path, ["true"]
    )
    builder.guest.assert_any_call("true", data=b"")
