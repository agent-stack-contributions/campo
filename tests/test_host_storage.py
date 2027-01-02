"""Host storage inventory and nonfatal doctor warnings."""

import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from control_plane.common.constants import CheckResult
from control_plane.host import cli, storage
from control_plane.host.cli_output import print_doctor
from control_plane.host.config import load

_CONFIG = Path("examples/host/connected-vm.yml")


def test_inventory(tmp_path: Path) -> None:
    files = {
        "sessions/request_dump_x.json": 1,
        "sessions/nested/request_dump_x.json": 2,
        "state.db": 3,
        "skills/a": 4,
        "memories/b": 5,
        "cache/scratch/old": 6,
        "cache/scratch/live/old": 7,
        "cache/scratch/live/new": 8,
        "cache/scratch/.last_prune": 0,
        "cache/pruned/file.txt": 7,
        "cache/other": 9,
        "project/.git/config": 10,
        "other": 11,
    }
    for name, size in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        os.utime(path, (1, 1))
    scratch = tmp_path / "cache/scratch"
    os.utime(scratch / "live", (1, 1))
    os.utime(scratch / "live/new", (3, 3))
    (tmp_path / "cycle").symlink_to(tmp_path)
    with (
        patch("builtins.open", side_effect=AssertionError),
        patch("io.open", side_effect=AssertionError),
    ):
        usage = storage._measure(tmp_path, 2)
    assert usage is not None
    assert usage.sizes == {
        "dumps": 1,
        "sessions/state": 5,
        "memories/skills": 9,
        "scratch": 21,
        "archives": 7,
        "caches": 9,
        "checkouts": 10,
        "other": 11,
    }
    assert usage.idle == 6
    assert usage.prune == "1970-01-01T00:00:01+00:00"


def test_unknown(tmp_path: Path) -> None:
    cfg = load(_CONFIG)
    cfg = replace(
        cfg, state_dir=tmp_path, hiring=replace(cfg.hiring, enabled=True, slots=1)
    )
    (tmp_path / "hermes/lead").mkdir(parents=True)
    with (
        patch("os.listdir", side_effect=PermissionError),
        patch("shutil.disk_usage", side_effect=PermissionError),
    ):
        results = storage.doctor_storage(cfg)
    assert results[-1].check == "hire-slot-1"
    assert all(r.skipped and "not measured" in r.detail for r in results)


def test_warning_and_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = replace(load(_CONFIG), state_dir=tmp_path)
    for idx, profile in enumerate(cfg.hermes.profiles, 1):
        home = tmp_path / "hermes" / profile.id
        home.mkdir(parents=True)
        (home / "file").write_bytes(b"a" * idx)
    with patch("shutil.disk_usage", return_value=SimpleNamespace(free=5 * 1024**3)):
        assert not storage.doctor_storage(cfg)[0].warning
    with patch("shutil.disk_usage", return_value=SimpleNamespace(free=1)):
        results = storage.doctor_storage(cfg)
    assert results[0].detail.endswith(
        "reviewer (3 bytes), architect (2 bytes), lead (1 bytes)"
    )
    assert "last prune attempt=unknown" in results[1].detail
    with patch.object(cli, "run_doctor", return_value=results):
        cli.main(["doctor", str(_CONFIG)])
        assert "[WARN] storage" in capsys.readouterr().out
        cli.main(["doctor", str(_CONFIG), "--json"])
        assert json.loads(capsys.readouterr().out)[0]["warning"] is True
        results.append(CheckResult("test", "error", False, "failed"))
        with pytest.raises(SystemExit) as exc:
            cli.main(["doctor", str(_CONFIG)])
        assert exc.value.code == 1


@pytest.mark.parametrize("linked", ["cache", "cache/scratch"])
def test_linked_scratch_path_is_not_ranked(tmp_path: Path, linked: str) -> None:
    cfg = replace(load(_CONFIG), state_dir=tmp_path)
    home = tmp_path / "hermes/lead"
    link = home / linked
    link.parent.mkdir(parents=True)
    target = tmp_path / "outside"
    (target / "scratch").mkdir(parents=True)
    (target / "scratch/file").write_bytes(b"abc")
    link.symlink_to(target if linked == "cache" else target / "scratch")
    (home / "other").write_bytes(b"partial")
    with patch("shutil.disk_usage", return_value=SimpleNamespace(free=1)):
        results = storage.doctor_storage(cfg)
    lead = next(r for r in results if r.check == "lead")
    assert lead.skipped
    assert lead.detail == "not measured"
    assert "lead" not in results[0].detail


def test_nested_link_activity_uses_link_not_target(tmp_path: Path) -> None:
    home = tmp_path / "home"
    job = home / "cache/scratch/job"
    job.mkdir(parents=True)
    (job / "file").write_bytes(b"abc")
    target = tmp_path / "target"
    target.write_bytes(b"outside")
    link = job / "link"
    link.symlink_to(target)
    for path in (job, job / "file", target):
        os.utime(path, (1, 1))
    os.utime(link, (3, 3), follow_symlinks=False)
    usage = storage._measure(home, 2)
    assert usage is not None
    assert usage.sizes["scratch"] == 3
    assert usage.idle == 0


def test_print_doctor_renders_fail_when_not_ok_even_if_warning(
    capsys: pytest.CaptureFixture[str],
) -> None:
    print_doctor(
        [
            CheckResult(
                "storage",
                "free disk",
                False,
                "disk check failed",
                "Inspect filesystem",
                warning=True,
            )
        ],
        as_json=False,
    )
    out = capsys.readouterr().out
    assert "[FAIL] storage | free disk: disk check failed" in out
    assert "fix: Inspect filesystem" in out
    assert "[WARN]" not in out
