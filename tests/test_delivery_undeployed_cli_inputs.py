"""CLI input safety tests for merged-but-undeployed inventory."""

import contextlib
import io
import json
import subprocess
from pathlib import Path

import pytest

from control_plane.delivery.undeployed import main


def _init_repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        "GIT_AUTHOR_NAME": "A",
        "GIT_AUTHOR_EMAIL": "a@x",
        "GIT_COMMITTER_NAME": "A",
        "GIT_COMMITTER_EMAIL": "a@x",
        "PATH": "/usr/bin:/bin",
    }

    def git(*args: str) -> str:
        done = subprocess.run(  # noqa: S603 -- fixed git args on tmp repo
            ["git", "-C", str(repo), *args],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
            env=env,
        )
        return done.stdout.strip()

    git("init", "-b", "main")
    (repo / "app.py").write_text("base\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD")
    (repo / "app.py").write_text("next\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "next")
    tip = git("rev-parse", "HEAD")
    return repo, base, tip


def _run_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


def test_cli_target_and_release_overrides_clear_stale_overlay_keys(
    tmp_path: Path,
) -> None:
    repo, base, tip = _init_repo(tmp_path)
    targets_json = tmp_path / "targets.json"
    targets_json.write_text(
        json.dumps(
            [
                {
                    "name": "tenant-a",
                    "running_ref": "stale-running-ref",
                    "ancestors": [tip, base],
                    "release_ref": "stale-release-ref",
                    "release_ancestors": [tip, base],
                }
            ]
        ),
        encoding="utf-8",
    )
    code, out, _ = _run_cli(
        "--repo",
        str(repo),
        "--targets-json",
        str(targets_json),
        "--target",
        f"tenant-a={base}",
        "--release",
        f"tenant-a={base}",
        "--format",
        "json",
    )
    assert code == 0
    (entry,) = json.loads(out)["targets"]
    assert entry["running_ref"] == base
    assert entry["release_sha"] == base
    assert [c["sha"] for c in entry["pending"]] == [tip]
    assert entry["unreleased_pending"] == [tip]

    # Failed CLI override clears stale overlay provenance instead of keeping it.
    code, out, _ = _run_cli(
        "--repo",
        str(repo),
        "--targets-json",
        str(targets_json),
        "--target",
        "tenant-a=does-not-exist",
        "--release",
        "tenant-a=does-not-exist",
        "--format",
        "json",
    )
    assert code == 0
    (entry,) = json.loads(out)["targets"]
    assert entry["status"] == "unknown-provenance"
    assert entry["running_ref"] == ""
    assert entry["release_sha"] == ""
    assert entry["pending"] == []


def test_cli_rejects_dash_prefixed_branch_target_and_release_refs(
    tmp_path: Path,
) -> None:
    repo, _base, _tip = _init_repo(tmp_path)
    code, out, _ = _run_cli(
        "--repo",
        str(repo),
        "--branch=--all",
        "--target",
        "tenant-a=--all",
        "--release",
        "tenant-a=--all",
        "--format",
        "json",
    )
    assert code == 0
    report = json.loads(out)
    (entry,) = report["targets"]
    assert entry["commits_unknown"] is True
    assert entry["status"] == "unknown-provenance"
    assert entry["running_ref"] == ""
    assert entry["release_sha"] == ""
    assert entry["pending"] == []


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        "{}",
        json.dumps([{"no_name": "x"}]),
        json.dumps(["not-a-dict"]),
    ],
)
def test_cli_rejects_invalid_targets_json(tmp_path: Path, payload: str) -> None:
    repo, _base, _tip = _init_repo(tmp_path)
    bad = tmp_path / "targets.json"
    bad.write_text(payload, encoding="utf-8")
    code, _out, err = _run_cli(
        "--repo", str(repo), "--targets-json", str(bad), "--format", "json"
    )
    assert code == 2
    assert "targets overlay" in err


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        "{}",
        json.dumps([{"owner": "one"}]),
        json.dumps(["not-a-dict"]),
    ],
)
def test_cli_rejects_invalid_commits_json(tmp_path: Path, payload: str) -> None:
    repo, _base, _tip = _init_repo(tmp_path)
    bad = tmp_path / "commits.json"
    bad.write_text(payload, encoding="utf-8")
    code, _out, err = _run_cli(
        "--repo", str(repo), "--commits-json", str(bad), "--format", "json"
    )
    assert code == 2
    assert "commits overlay" in err


def test_cli_explicit_empty_provenance_is_preserved_and_fails_closed(
    tmp_path: Path,
) -> None:
    repo, base, _tip = _init_repo(tmp_path)
    targets_json = tmp_path / "targets.json"
    targets_json.write_text(
        json.dumps([{"name": "tenant-a", "running_sha": base, "provenance": ""}]),
        encoding="utf-8",
    )
    code, out, _ = _run_cli(
        "--repo",
        str(repo),
        "--targets-json",
        str(targets_json),
        "--format",
        "json",
    )
    assert code == 0
    (entry,) = json.loads(out)["targets"]
    assert entry["provenance"] == ""
    assert entry["status"] == "unknown-provenance"
    assert entry["pending"] == []


def test_cli_overrides_clear_alias_and_extra_unknown_keys_and_empty_override(
    tmp_path: Path,
) -> None:
    repo, base, tip = _init_repo(tmp_path)
    targets_json = tmp_path / "targets.json"
    targets_json.write_text(
        json.dumps(
            [
                {
                    "name": "tenant-a",
                    "running_ref": base,
                    "ancestors": [tip, base],
                    "unreviewed_running_shas": ["stale-run"],
                    "unreviewed_shas": ["stale-alias"],
                    "running_extra_unknown": True,
                    "release_ref": base,
                    "release_ancestors": [tip, base],
                    "unreviewed_release_shas": ["stale-rel"],
                    "release_extra_unknown": True,
                }
            ]
        ),
        encoding="utf-8",
    )
    code, out, _ = _run_cli(
        "--repo",
        str(repo),
        "--targets-json",
        str(targets_json),
        "--target",
        f"tenant-a={tip}",
        "--release",
        f"tenant-a={tip}",
        "--format",
        "json",
    )
    assert code == 0
    (entry,) = json.loads(out)["targets"]
    assert entry["status"] == "up-to-date"
    assert entry["unreviewed_running_shas"] == []
    assert entry["unreviewed_release_shas"] == []

    # Explicit empty override must clear overlay refs rather than falling back.
    code, out, _ = _run_cli(
        "--repo",
        str(repo),
        "--targets-json",
        str(targets_json),
        "--target",
        "tenant-a=",
        "--release",
        "tenant-a=",
        "--format",
        "json",
    )
    assert code == 0
    (entry,) = json.loads(out)["targets"]
    assert entry["status"] == "unknown-provenance"
    assert entry["running_ref"] == ""
    assert entry["release_sha"] == ""
    assert entry["pending"] == []
    assert entry["unreviewed_running_shas"] == []
    assert entry["unreviewed_release_shas"] == []


def test_cli_bad_or_empty_release_override_at_tip_fails_closed(tmp_path):
    repo, _base, tip = _init_repo(tmp_path)
    code, baseline_out, _ = _run_cli(
        "--repo",
        str(repo),
        "--target",
        f"tenant-a={tip}",
        "--format",
        "json",
    )
    assert code == 0
    (baseline,) = json.loads(baseline_out)["targets"]
    assert baseline["status"] == "up-to-date"
    prev_path = tmp_path / "previous.json"
    prev_path.write_text(
        json.dumps({"tenant-a": baseline["assessment_fingerprint"]}),
        encoding="utf-8",
    )

    for bad_release in ("tenant-a=does-not-exist", "tenant-a="):
        code, out, _ = _run_cli(
            "--repo",
            str(repo),
            "--target",
            f"tenant-a={tip}",
            "--release",
            bad_release,
            "--previous-assessment-json",
            str(prev_path),
            "--format",
            "json",
        )
        assert code == 0
        (entry,) = json.loads(out)["targets"]
        assert entry["status"] == "unknown-provenance"
        assert entry["extra_unknown"] is True
        assert entry["release_sha"] == ""
        assert entry["previous_assessment_valid"] is False
        assert entry["previous_assessment_stale"] is True
