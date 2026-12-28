"""Explicit --snapshot-dir handling for host scorecard refreshes."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from control_plane.host import scorecard


def test_scorecard_main_honors_explicit_snapshot_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "web"
    snap_dir = tmp_path / "private-snapshots"
    snap_dir.mkdir()

    def fake_collect(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        Path(cmd[cmd.index("--out") + 1]).write_text("[]", encoding="utf-8")
        (
            Path(cmd[cmd.index("--publish-scores") + 1]) / "score-snapshot.json"
        ).write_text('{"ok": true}', encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_collect)
    scorecard.main(
        [
            "--paperclip-url",
            "http://127.0.0.1:3100",
            "--company-id",
            "c1",
            "--git-provider",
            "forgejo",
            "--git-url",
            "http://127.0.0.1:3000",
            "--repository",
            "org/repo",
            "--output-dir",
            str(out_dir),
            "--snapshot-dir",
            str(snap_dir),
            "--host-name",
            "vm",
        ]
    )
    assert (snap_dir / "score-snapshot.json").read_text("utf-8") == '{"ok": true}'
    assert (snap_dir / "score-snapshot.json").stat().st_mode & 0o777 == 0o600
    assert not (out_dir / "score-snapshot.json").exists()
    assert not (out_dir.parent / "score-snapshot.json").exists()


@pytest.mark.parametrize("relative", ["", "nested"])
def test_scorecard_main_rejects_snapshot_dir_inside_output_dir(
    tmp_path: Path, relative: str
) -> None:
    out_dir = tmp_path / "web"
    snap_dir = out_dir / relative if relative else out_dir
    with pytest.raises(ValueError, match="outside the scorecard web directory"):
        scorecard.main(
            [
                "--paperclip-url",
                "http://127.0.0.1:3100",
                "--company-id",
                "c1",
                "--git-provider",
                "forgejo",
                "--git-url",
                "http://127.0.0.1:3000",
                "--repository",
                "org/repo",
                "--output-dir",
                str(out_dir),
                "--snapshot-dir",
                str(snap_dir),
                "--host-name",
                "vm",
            ]
        )
