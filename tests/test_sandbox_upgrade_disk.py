"""Check that upgrade inputs are admitted before a builder or upload starts."""

import pytest

from control_plane.sandbox import bundle, upgrade


class FakeLab:
    def __init__(self, root, free):
        self.state = root / "state.json"
        self.free = free
        self.calls = []
        self.df_calls = []

    def read(self):
        return {}

    def boot(self, _state):
        self.calls.append("boot")

    def stage_source(self, _target):
        self.calls.append("stage")

    def manage(self, _target, operation, capture=False):
        self.calls.append(operation)
        assert capture == (operation == "reuse-inputs")
        return b"not-ready" if operation == "reuse-inputs" else b""

    def source(self, _target):
        return "/guest/releases/target/source"

    def guest(self, *args, **kwargs):
        assert args[0] == "df"
        self.calls.append("df")
        self.df_calls.append((args, kwargs))
        return f"Avail\n{self.free}\n".encode()

    def upload_bundle(self, _target, _archive):
        self.calls.append("upload")


def prepare(monkeypatch, tmp_path, free):
    lab = FakeLab(tmp_path, free)
    monkeypatch.setattr(
        upgrade, "revision_directory", lambda *_args: tmp_path / "package"
    )
    monkeypatch.setattr(
        upgrade.cache, "digest_inputs", lambda *_args, **_kwargs: "fingerprint"
    )
    return lab


def test_upgrade_refuses_before_building_or_uploading(monkeypatch, tmp_path):
    required = bundle.prebuild_required_space(bundle.PREBUILD_DOWNLOAD)
    lab = prepare(monkeypatch, tmp_path, required - 1)

    def unexpected_build(*_args):
        raise AssertionError("the builder must not start after a disk refusal")

    monkeypatch.setattr(upgrade, "build_bundle", unexpected_build)
    with pytest.raises(RuntimeError, match="Not enough free disk space") as error:
        upgrade.inputs(lab, {"revision": "target"})

    assert f"{required:,} bytes are needed" in str(error.value)
    assert lab.calls == ["boot", "stage", "reuse-inputs", "df"]
    assert lab.df_calls[0][0][-1] == "/guest/releases/target"
    assert not (tmp_path / "bundles" / "fingerprint.tar").exists()


def test_upgrade_passes_when_the_estimate_fits_and_then_builds(monkeypatch, tmp_path):
    lab = prepare(
        monkeypatch, tmp_path, bundle.prebuild_required_space(bundle.PREBUILD_DOWNLOAD)
    )

    def build(_lab, _revision, archive):
        lab.calls.append("build")
        archive.write_bytes(b"small test bundle")

    monkeypatch.setattr(upgrade, "build_bundle", build)
    archive = upgrade.inputs(lab, {"revision": "target"})

    assert archive == tmp_path / "bundles" / "fingerprint.tar"
    assert lab.calls == [
        "boot",
        "stage",
        "reuse-inputs",
        "df",
        "build",
        "upload",
        "preflight",
    ]
    assert lab.df_calls[0][1]["capture"] is True


def cache_archive(tmp_path, size=1024):
    directory = tmp_path / "bundles"
    directory.mkdir()
    archive = directory / "fingerprint.tar"
    archive.write_bytes(b"x" * size)
    return archive


def test_upgrade_refuses_cached_archive_before_uploading(monkeypatch, tmp_path):
    size = 1024
    archive = cache_archive(tmp_path, size)
    required = bundle.prebuild_required_space(size)
    # This free space would pass the post-upload check (size + 2 GiB) but
    # not the pre-upload check, which must also reserve the archive itself.
    assert required - 1 >= bundle.required_space(size)
    lab = prepare(monkeypatch, tmp_path, required - 1)

    def unexpected_build(*_args):
        raise AssertionError("a cached archive must not trigger the builder")

    monkeypatch.setattr(upgrade, "build_bundle", unexpected_build)
    with pytest.raises(RuntimeError, match="Not enough free disk space") as error:
        upgrade.inputs(lab, {"revision": "target"})

    assert f"{required:,} bytes are needed" in str(error.value)
    assert lab.calls == ["boot", "stage", "reuse-inputs", "df"]
    assert archive.read_bytes() == b"x" * size


def test_upgrade_passes_cached_archive_when_prebuild_space_fits(monkeypatch, tmp_path):
    size = 1024
    archive = cache_archive(tmp_path, size)
    lab = prepare(monkeypatch, tmp_path, bundle.prebuild_required_space(size))

    def unexpected_build(*_args):
        raise AssertionError("a cached archive must not trigger the builder")

    monkeypatch.setattr(upgrade, "build_bundle", unexpected_build)
    result = upgrade.inputs(lab, {"revision": "target"})

    assert result == archive
    assert lab.calls == [
        "boot",
        "stage",
        "reuse-inputs",
        "df",
        "upload",
        "preflight",
    ]
    assert lab.df_calls[0][1]["capture"] is True
