"""Check guest disk space and the lifetime of upgrade archives."""

import shutil
import tarfile
from types import SimpleNamespace

import pytest

from control_plane.sandbox import bundle, cache, install, paperclip_cli


def test_unpack_refuses_low_space_before_opening_the_archive(tmp_path, monkeypatch):
    uploaded = tmp_path / "inputs.tar"
    uploaded.write_bytes(b"not a tar; extraction must not start")
    required = bundle.required_space(uploaded.stat().st_size)

    def disk_usage(path):
        assert path == tmp_path
        return SimpleNamespace(free=required - 1)

    monkeypatch.setattr(shutil, "disk_usage", disk_usage)
    stage = tmp_path / "inputs"
    with pytest.raises(
        RuntimeError, match=r"Not enough free disk space.*unpack"
    ) as err:
        bundle.prepare_inputs(tmp_path, stage)
    assert f"{required:,} bytes are needed" in str(err.value)
    assert uploaded.is_file()
    assert not (tmp_path / "inputs.tmp").exists()
    assert not stage.exists()


def test_admit_drops_archives_before_pip_and_image_validation(tmp_path, monkeypatch):
    uploaded = tmp_path / "inputs.tar"
    stage = tmp_path / "inputs"
    images = stage / "images.tar"
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"inputs":"pins","managed_hermes_image":"image","images":{}}')
    image_file = tmp_path / "images.tar"
    image_file.write_bytes(b"fixture")
    with tarfile.open(uploaded, "w") as archive:
        archive.add(manifest, arcname=manifest.name)
        archive.add(image_file, arcname=image_file.name)

    # Exactly the estimate is enough; no real package install or Docker is needed.
    free = bundle.required_space(uploaded.stat().st_size)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=free))
    monkeypatch.setattr(cache, "input_digest", lambda root: "pins")
    monkeypatch.setattr(cache, "manifests", lambda interpreter: ({}, "proxy"))
    monkeypatch.setattr(bundle, "validate_sources", lambda stage, specs: None)
    monkeypatch.setattr(paperclip_cli, "validate", lambda path: None)
    monkeypatch.setattr(bundle, "image_refs", lambda specs, proxy: set())
    calls = []

    def run(*args):
        assert not uploaded.exists()
        assert images.is_file()
        calls.append(args[0])

    def validate_runtimes(metadata):
        assert not images.exists()
        assert not (stage / ".admitted").exists()

    monkeypatch.setattr(install, "run", run)
    monkeypatch.setattr(bundle, "validate_runtimes", validate_runtimes)
    bundle.admit(tmp_path)

    assert calls == ["python3", str(stage / "venv/bin/python"), "docker"]
    assert (stage / ".admitted").is_file()
