"""Keep pinned Ansible collections available across sandbox builds."""

import hashlib
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile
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
    upgrade.prepare_dependencies(builder, "old", tmp_path / "bundle.tar", ["true"])
    builder.guest.assert_any_call("true", data=b"")


def test_prepare_dependencies_stages_and_replaces_in_archive_parent(
    tmp_path, monkeypatch
):
    pins = b"pinned collections"
    key = hashlib.sha256(pins).hexdigest()
    guest_dir = tmp_path / "guest"
    cache_dir = tmp_path / "cache"
    remote_dir = guest_dir / "collection-archives" / key
    remote_dir.mkdir(parents=True)
    cache_dir.mkdir()
    local = cache_dir / f"collections-{key}.tar"
    local.write_bytes(b"old")
    monkeypatch.setattr(upgrade, "command", Mock(return_value=pins))
    monkeypatch.setattr(upgrade, "GUEST", str(guest_dir))

    builder = Mock()

    def guest(*args, capture=False, **_kwargs):
        if args[0] == "ls":
            return b"collection-archives\n"
        if args[:2] == ("tar", "-cf"):
            return b"new tar bytes"
        assert capture is False
        return b""

    builder.guest.side_effect = guest
    seen_replaces: list[tuple[Path, Path]] = []
    real_replace = Path.replace

    def tracking_replace(self: Path, target: Path) -> Path:
        seen_replaces.append((self, Path(target)))
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", tracking_replace)
    upgrade.prepare_dependencies(builder, "rev", cache_dir / "bundle.tar", ["true"])

    assert len(seen_replaces) == 1
    staged, destination = seen_replaces[0]
    assert staged.parent == cache_dir
    assert destination == local
    assert local.read_bytes() == b"new tar bytes"
    assert list(cache_dir.iterdir()) == [local]


def test_prepare_dependencies_unlinks_temp_file_on_write_failure(tmp_path, monkeypatch):
    pins = b"pinned collections"
    key = hashlib.sha256(pins).hexdigest()
    guest_dir = tmp_path / "guest"
    cache_dir = tmp_path / "cache"
    remote_dir = guest_dir / "collection-archives" / key
    remote_dir.mkdir(parents=True)
    cache_dir.mkdir()
    local = cache_dir / f"collections-{key}.tar"
    local.write_bytes(b"previous")
    monkeypatch.setattr(upgrade, "command", Mock(return_value=pins))
    monkeypatch.setattr(upgrade, "GUEST", str(guest_dir))

    builder = Mock()

    def guest(*args, **_kwargs):
        if args[0] == "ls":
            return b"collection-archives\n"
        if args[:2] == ("tar", "-cf"):
            return b"partial tar bytes"
        return b""

    builder.guest.side_effect = guest

    class FailingTemp:
        def __init__(self, **kwargs):
            self._file = NamedTemporaryFile(**kwargs)
            self.name = self._file.name

        def __enter__(self):
            self._file.__enter__()
            return self

        def __exit__(self, exc_type, exc, tb):
            return self._file.__exit__(exc_type, exc, tb)

        def write(self, _data: bytes) -> int:
            raise OSError("disk full")

    monkeypatch.setattr(upgrade, "NamedTemporaryFile", FailingTemp)
    with pytest.raises(OSError, match="disk full"):
        upgrade.prepare_dependencies(builder, "rev", cache_dir / "bundle.tar", ["true"])

    assert local.read_bytes() == b"previous"
    assert list(cache_dir.iterdir()) == [local]
