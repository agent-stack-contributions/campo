"""Exercise dump retention through the connected host CLI."""

import os
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from control_plane.host import cli
from control_plane.host.config import load
from control_plane.host.storage import retention
from control_plane.host.storage.policy import parse_retention


@pytest.fixture
def config(tmp_path: Path) -> Path:
    source = Path("examples/host/connected-vm.yml").read_text()
    path = tmp_path / "host.yml"
    path.write_text(
        "state_dir: state\n"
        + source.replace(
            "- id: lead",
            """- id: lead
      dump_retention:
        min_age_hours: 2
        max_age_hours: 24
        max_bytes: 12""",
        )
    )
    return path


def _dump(directory: Path, label: str, hours: int) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"request_dump_{label}.json"
    path.write_text("secret")
    then = time.time() - hours * 3600
    os.utime(path, (then, then))
    return path


def _sessions(config: Path) -> Path:
    return config.parent / "state/hermes/lead/sessions"


def test_preview_and_apply(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _sessions(config)
    dumps = [_dump(root, str(n), n) for n in (1, 4, 9, 25)]
    nested = _dump(root / "nested", "old", 99)
    link = root / "request_dump_link.json"
    link.symlink_to(nested)
    history = root / "history.json"
    history.write_text("secret")
    os.mkfifo(root / "request_dump_pipe.json")
    before = set(root.iterdir())
    with (
        patch("os.rename", side_effect=AssertionError),
        patch("os.unlink", side_effect=AssertionError),
    ):
        cli.main(["prune-dumps", str(config)])
    report = capsys.readouterr().out
    assert set(root.iterdir()) == before
    assert "dry run" in report
    assert "expected bytes saved: 12" in report
    assert "secret" not in report
    assert "nested" not in report
    assert "keep (minimum age)" in report
    assert "keep (within limits)" in report
    assert report.index("would delete (age limit)") < report.index(
        "would delete (size limit)"
    )
    assert "skipped: no dump retention" in report
    cli.main(["prune-dumps", str(config), "--apply"])
    assert set(root.iterdir()) == before - set(dumps[2:])
    assert nested.exists()
    assert link.is_symlink()
    assert "deleted bytes: 12" in capsys.readouterr().out


def test_minimum_wins(config: Path) -> None:
    root = _sessions(config)
    files = [_dump(root, str(i), 1) for i in range(3)]
    cli.main(["prune-dumps", str(config), "--apply"])
    assert all(f.exists() for f in files)


@pytest.mark.parametrize("part", ["state", "hermes", "lead", "sessions"])
def test_parent_link(config: Path, part: str) -> None:
    root = _sessions(config)
    old = _dump(root, "old", 25)
    directory = next(p for p in (root, *root.parents) if p.name == part)
    other = config.parent / "other"
    directory.rename(other)
    directory.symlink_to(other)
    with pytest.raises(SystemExit, match="1"):
        cli.main(["prune-dumps", str(config), "--apply"])
    assert old.exists()


@pytest.mark.parametrize("early", [True, False])
def test_replacement(
    config: Path, early: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _sessions(config)
    old = _dump(root, "old", 25)
    replacement = root / "replacement"
    replacement.write_text("new")
    original = retention._remove if early else os.rename

    def swap(*args, **kwargs):
        replacement.replace(old)
        return original(*args, **kwargs)

    target = (
        patch.object(retention, "_remove", swap) if early else patch("os.rename", swap)
    )
    with target, pytest.raises(SystemExit, match="1"):
        cli.main(["prune-dumps", str(config), "--apply"])
    assert old.read_text() == "new"
    assert "changed since scan" in capsys.readouterr().out


def test_unreadable_or_wrong_uid(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _dump(_sessions(config), "old", 25)
    for failure in (
        patch("os.listdir", side_effect=PermissionError),
        patch("os.geteuid", return_value=-1),
    ):
        with failure, pytest.raises(SystemExit, match="1"):
            cli.main(["prune-dumps", str(config), "--apply"])
        output = capsys.readouterr().out
        assert "unreadable" in output
        assert "deleted bytes" not in output
        assert old.exists()


def test_sessions_wrong_uid(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old = _dump(_sessions(config), "old", 25)
    real_fstat = os.fstat
    calls = 0

    def fstat_with_wrong_sessions_owner(fd: int) -> os.stat_result:
        nonlocal calls
        calls += 1
        info = real_fstat(fd)
        if calls == 2:
            return os.stat_result((*info[:4], info.st_uid + 1, *info[5:]))
        return info

    with (
        patch("os.fstat", side_effect=fstat_with_wrong_sessions_owner),
        pytest.raises(SystemExit, match="1"),
    ):
        cli.main(["prune-dumps", str(config), "--apply"])
    output = capsys.readouterr().out
    assert "unreadable" in output
    assert "deleted bytes" not in output
    assert old.exists()


@pytest.mark.parametrize("bad", [None, False, 0, -1, 25, "2"])
def test_bad_limits(bad: object) -> None:
    with pytest.raises(ValueError, match="min_age_hours"):
        parse_retention(
            {
                "dump_retention": {
                    "min_age_hours": bad,
                    "max_age_hours": 24,
                    "max_bytes": 1,
                }
            },
            "test",
        )


def test_explicit_apply_only(config: Path) -> None:
    old = _dump(_sessions(config), "old", 25)
    with pytest.raises(SystemExit, match="2"):
        cli.main(["prune-dumps", str(config), "--app"])
    assert old.exists()


def test_volume(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _sessions(config).mkdir(parents=True)
    host = load(config)
    hiring = replace(host.hiring, enabled=True, slots=1)
    retention.prune_dumps(replace(host, hiring=hiring), apply=True)
    assert "hire-slot-1: skipped: Docker volume" in capsys.readouterr().out
