"""Host policy and runtime failure boundaries for archive cleanup."""

import importlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from control_plane.host import cli
from control_plane.host.config import HostConfig, load
from control_plane.host.storage import archive_runtime as worker
from control_plane.host.storage import archives
from control_plane.host.storage.policy import ArchiveRetention, parse_archives


def archive(home: Path, name: str, stamp: int = 1) -> Path:
    path = home / "cache" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"abc")
    os.utime(path, (stamp, stamp))
    return path


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "lead"
    path.mkdir()
    with closing(sqlite3.connect(path / "state.db")) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("create table messages(content text)")
    return path


def run(home: Path, **kwargs: Any) -> dict[str, Any]:
    info = home.lstat()
    options = {
        "apply": True,
        "identity": [info.st_dev, info.st_ino],
        "min_age_hours": 24,
        "max_deletions": 1,
        "timeout_seconds": 60,
        "duplicates": False,
    }
    return worker.sweep(home, options | kwargs)


@pytest.mark.parametrize("age", [0, 23, True, 24.5])
def test_minimum(age: Any) -> None:
    with pytest.raises(ValueError, match="archive_retention"):
        parse_archives({"archive_retention": {"min_age_hours": age}}, "test")


def test_only_young(home: Path) -> None:
    fresh = archive(home, "pruned/new")
    fresh.touch()
    with patch.object(worker, "references") as reader:
        assert run(home, min_age_hours=0)["kept"]["young"]["files"] == 1
        reader.assert_not_called()
    assert fresh.read_bytes() == b"abc"


def test_preview_cap_and_isolation(home: Path) -> None:
    protected = [archive(home, f"pruned/{n}.json") for n in range(100)]
    other = archive(home.parent / "second", "pruned/orphan")
    nested = archive(home / "profiles/nested", "pruned/orphan")
    newer = archive(home, "pruned/orphan", 3)
    older = archive(home, "spillover/orphan", 2)
    with patch.object(
        worker, "references", return_value={str(p.relative_to(home)) for p in protected}
    ) as reader:
        report = run(home, apply=False, duplicates=True)
        reader.assert_called_once_with(home)
        assert report["duplicates"] == {
            "bytes": 303,
            "referenced_bytes": 297,
            "partial": False,
        }
        assert report["kept"]["would_remove"]["files"] == 1
        assert report["removed"]["files"] == 0
        assert newer.exists()
        assert older.exists()
        assert run(home)["kept"]["cap"]["files"] == 1
        assert not older.exists()
        assert newer.exists()
        assert run(home)["removed"]["files"] == 1
    assert not newer.exists()
    assert all(p.read_bytes() == b"abc" for p in [*protected, nested, other])


def test_hard_links_and_partial_measurement(home: Path) -> None:
    path = archive(home, "pruned/link")
    alias = path.with_name("alias")
    alias.hardlink_to(path)
    with patch.object(worker, "references", return_value=set()):
        report = run(home, duplicates=True, timeout_seconds=0)
    assert report["scanned"] == {"files": 1, "bytes": 3}
    assert report["duplicates"]["partial"]
    assert alias.exists()
    assert path.exists()


def test_digest_checks_deadline_before_opening_empty_archive(home: Path) -> None:
    empty = archive(home, "pruned/empty")
    empty.write_bytes(b"")
    os.utime(empty, (1, 1))
    entry = worker.Entry(
        directory=0,
        ref="cache/pruned/empty",
        info=empty.lstat(),
    )
    with patch.object(os, "open", side_effect=AssertionError("should not open")):
        with pytest.raises(TimeoutError):
            worker.digest(entry, 0.0)
    with patch.object(worker, "references", return_value=set()):
        report = run(home, duplicates=True, timeout_seconds=0, apply=False)
    assert report["scanned"] == {"files": 1, "bytes": 0}
    assert report["duplicates"]["partial"]


def test_mint_launcher_shell_parser(tmp_path: Path) -> None:
    root = tmp_path / "hermes-src"
    root.mkdir()
    launcher = tmp_path / "hermes"
    script = (
        f"import sys\n"
        f"sys.path.insert(0, {str(root)!r})\n"
        f"print('--print-runtime-command')\n"
    )
    launcher.write_text(
        f'#!/bin/sh\n# pinned launcher comment\nexec {sys.executable} -I -c "{script}" "$@"\n'
    )
    launcher.chmod(0o700)
    with patch.object(
        shutil,
        "which",
        side_effect=lambda s: str(launcher) if s == "hermes" else s,
    ):
        assert archives.interpreter("hermes") == (sys.executable, str(root))
    # Reject launchers missing the pinned flag or using a relative root.
    bad_script = "import sys\nsys.path.insert(0, 'rel')\n"
    launcher.write_text(f'#!/bin/sh\nexec {sys.executable} -I -c "{bad_script}" "$@"\n')
    with (
        patch.object(
            shutil,
            "which",
            side_effect=lambda s: str(launcher) if s == "hermes" else s,
        ),
        pytest.raises(ValueError, match="resolve Python"),
    ):
        archives.interpreter("hermes")


@pytest.mark.parametrize(
    "problem",
    ["missing", "locked", "corrupt", "import", "partial", "timeout", "type", "unknown"],
)
def test_unknown_means_no_deletion(home: Path, problem: str) -> None:
    path = archive(home, "pruned/old")
    db = home / "state.db"
    with (
        closing(sqlite3.connect(db)) as conn,
        patch.object(importlib, "import_module") as module,
    ):
        reader = module.return_value.referenced_archive_refs
        reader.return_value = set()
        if problem == "missing":
            db.unlink()
        elif problem == "locked":
            conn.execute("begin exclusive")
        elif problem == "corrupt":
            db.write_bytes(b"broken")
        elif problem == "import":
            module.side_effect = ImportError
        elif problem == "partial":
            reader.side_effect = sqlite3.DatabaseError
        elif problem == "timeout":
            reader.side_effect = TimeoutError
        elif problem == "type":
            reader.return_value = []
        else:
            reader.return_value = None
        report = run(home)
    assert report["errors"]
    assert not report["removed"]["files"]
    assert path.exists()


@pytest.mark.parametrize("folder", [".", "cache", "cache/pruned", "cache/spillover"])
def test_linked_directory(home: Path, folder: str) -> None:
    path = archive(home, "pruned/file")
    archive(home, "spillover/file")
    directory = home / folder
    target = home.parent / "moved"
    directory.rename(target)
    directory.symlink_to(target)
    with patch.object(worker, "references", return_value=set()):
        assert run(home)["errors"]
        assert path.exists()


def test_wrong_owner(home: Path) -> None:
    path = archive(home, "pruned/file")
    with (
        patch.object(os, "geteuid", return_value=os.geteuid() + 1),
        patch.object(worker, "references", return_value=set()),
    ):
        assert run(home)["errors"]
        assert path.exists()


def test_interruption_and_recheck(home: Path) -> None:
    def refresh(_: Path) -> set[str]:
        second.touch()
        return set()

    first = archive(home, "pruned/a")
    second = archive(home, "pruned/b")
    real_remove = worker.remove

    def interrupt(item: worker.Entry, cutoff: int) -> str:
        if item.name == "b":
            raise KeyboardInterrupt
        return real_remove(item, cutoff)

    with patch.object(worker, "references", return_value=set()):
        with (
            patch.object(worker, "remove", interrupt),
            pytest.raises(KeyboardInterrupt),
        ):
            run(home, max_deletions=2)
        assert not first.exists()
        assert second.exists()
        with patch.object(worker, "references", side_effect=refresh):
            assert run(home)["kept"]["changed"]["files"] == 1
        os.utime(second, (1, 1))
        assert run(home)["removed"]["files"] == 1
        assert not second.exists()


def test_container_route(home: Path) -> None:
    with (
        patch.object(shutil, "which", return_value="/bin/docker"),
        patch.object(subprocess, "run") as ps,
    ):
        ps.return_value.returncode = 0
        ps.return_value.stdout = ""
        info = os.stat_result((0, 0, 0, 0, 1001, 1002, 0, 0, 0, 0))
        with pytest.raises(ValueError, match="stopped"):
            archives.container_command(home, info)
        ps.return_value.stdout = "a" * 64
        cmd = archives.container_command(home, info)
        assert "exec" in cmd
        assert "1001:1002" in cmd
        assert "HERMES_HOME=/opt/data" in cmd


def test_host_route(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    launcher = tmp_path / "hermes"
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o700)
    with pytest.raises(ValueError, match="resolve Python"):
        archives.interpreter(str(launcher))
    launcher.write_text(f"#!{sys.executable}\n")
    source = Path("examples/host/connected-vm.yml").read_text()
    path = tmp_path / "host.yml"
    path.write_text(
        "state_dir: state\n"
        + source.replace("- id: lead", "- id: lead\n      archive_retention: {}")
    )
    (tmp_path / "state/hermes/lead").mkdir(parents=True)
    with patch.object(
        shutil,
        "which",
        side_effect=lambda s: str(launcher) if s == "hermes" else s,
    ):
        cli.main(["prune-archives", str(path)])
    assert "dry run\nlead: archives {" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(["prune-archives", str(path), "--app"])


def _container_config(root: Path) -> tuple[HostConfig, Path]:
    base = root.resolve()
    cfg_path = base / "host.yml"
    example = Path("examples/host/connected-vm.yml").read_text()
    cfg_path.write_text(
        f"state_dir: {base / 'state'}\n"
        + example.replace("runtime: host", "runtime: container")
    )
    home = base / "state/hermes/lead"
    home.mkdir(parents=True)
    (home.parent / "compose.yaml").write_text("services: {}\n")
    return load(cfg_path, preserve_state_links=True, resolve_browser_access=False), home


@pytest.mark.parametrize("target", ["state", "state/hermes", "state/hermes/lead"])
def test_container_rejects_symlinked_path(tmp_path: Path, target: str) -> None:
    config, home = _container_config(tmp_path)
    victim = tmp_path.resolve() / target
    moved = tmp_path.resolve() / "moved"
    victim.rename(moved)
    victim.symlink_to(moved)
    with (
        patch.object(shutil, "which", return_value="/bin/docker"),
        patch.object(subprocess, "run") as run_mock,
        pytest.raises(ValueError, match="unsafe profile home"),
    ):
        archives.run_profile(config, home, ArchiveRetention(), False, False)
    run_mock.assert_not_called()


def test_container_rejects_non_dir_and_foreign_home(tmp_path: Path) -> None:
    config, home = _container_config(tmp_path)
    with (
        patch.object(shutil, "which", return_value="/bin/docker"),
        patch.object(subprocess, "run") as run_mock,
        patch.object(os, "geteuid", return_value=os.geteuid() + 1),
        pytest.raises(ValueError, match="unsafe profile home"),
    ):
        archives.run_profile(config, home, ArchiveRetention(), False, False)
    run_mock.assert_not_called()
    (home.parent / "compose.yaml").unlink()
    home.rmdir()
    home.write_text("not a directory\n")
    with (
        patch.object(shutil, "which", return_value="/bin/docker"),
        patch.object(subprocess, "run") as run_mock,
        pytest.raises(ValueError, match="unsafe profile home"),
    ):
        archives.run_profile(config, home, ArchiveRetention(), False, False)
    run_mock.assert_not_called()


@pytest.mark.parametrize("kind", ["missing", "symlink", "directory", "foreign"])
def test_container_rejects_unsafe_compose(tmp_path: Path, kind: str) -> None:
    config, home = _container_config(tmp_path)
    compose = home.parent / "compose.yaml"
    real_fstat = os.fstat

    def fake_fstat(fd: int) -> os.stat_result:
        info = real_fstat(fd)
        if stat.S_ISREG(info.st_mode):
            return os.stat_result(
                (
                    info.st_mode,
                    info.st_ino,
                    info.st_dev,
                    info.st_nlink,
                    info.st_uid + 1,
                    info.st_gid,
                    info.st_size,
                    info.st_atime,
                    info.st_mtime,
                    info.st_ctime,
                )
            )
        return info

    if kind == "missing":
        compose.unlink()
    elif kind == "symlink":
        compose.unlink()
        outside = tmp_path.resolve() / "outside.yaml"
        outside.write_text("services: {}\n")
        compose.symlink_to(outside)
    elif kind == "directory":
        compose.unlink()
        compose.mkdir()
    with (
        patch.object(shutil, "which", return_value="/bin/docker"),
        patch.object(subprocess, "run") as run_mock,
        patch.object(os, "fstat", fake_fstat if kind == "foreign" else real_fstat),
        pytest.raises(ValueError, match=r"unsafe compose\.yaml"),
    ):
        archives.run_profile(config, home, ArchiveRetention(), False, False)
    run_mock.assert_not_called()


def test_container_accepts_verified_home_and_compose(tmp_path: Path) -> None:
    config, home = _container_config(tmp_path)
    ps_result = subprocess.CompletedProcess([], 0, stdout="b" * 64 + "\n", stderr="")
    exec_result = subprocess.CompletedProcess(
        [], 0, stdout=json.dumps({"errors": [], "removed": {"files": 0}}), stderr=""
    )
    with (
        patch.object(shutil, "which", return_value="/bin/docker"),
        patch.object(
            subprocess, "run", side_effect=[ps_result, exec_result]
        ) as run_mock,
    ):
        report = archives.run_profile(config, home, ArchiveRetention(), False, False)
    assert report == {"errors": [], "removed": {"files": 0}}
    assert run_mock.call_count == 2
