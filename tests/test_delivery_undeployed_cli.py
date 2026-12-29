"""CLI-level tests for merged-but-undeployed inventory.

Real git repos: unreadable branches, off-branch running/release refs,
unknown release state, --no-ff merge attribution, previous-report
round-trip, and release-only unreviewed commits.
"""

import contextlib
import io
import json
import subprocess

from control_plane.delivery.undeployed import main


def test_cli_gathers_running_and_merged_from_git(tmp_path):
    import subprocess

    from control_plane.delivery.undeployed import main

    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        "GIT_AUTHOR_NAME": "A",
        "GIT_AUTHOR_EMAIL": "a@x",
        "GIT_COMMITTER_NAME": "A",
        "GIT_COMMITTER_EMAIL": "a@x",
        "PATH": "/usr/bin:/bin",
    }

    def git(*a):
        subprocess.run(  # noqa: S603 -- fixed git args on a tmp repo
            ["git", "-C", str(repo), *a],  # noqa: S607
            check=True,
            capture_output=True,
            env=env,
        )

    git("init", "-b", "main")
    (repo / "app.py").write_text("x\n")
    git("add", ".")
    git("commit", "-m", "base")
    base = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), "rev-parse", "HEAD"],  # noqa: S607 -- tmp repo
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()
    (repo / "migrations").mkdir()
    (repo / "migrations" / "0001.sql").write_text("x\n")
    git("add", ".")
    git("commit", "-m", "migration")
    import contextlib
    import io

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert (
            main(
                [
                    "--repo",
                    str(repo),
                    "--branch",
                    "main",
                    f"--target=tenant-a={base}",
                    "--format",
                    "json",
                ]
            )
            == 0
        )
    report = __import__("json").loads(buf.getvalue())
    (t,) = report["targets"]
    assert t["status"] == "pending"
    assert len(t["pending"]) == 1
    assert t["pending"][0]["effects"] == ["migration"]


# --- CLI-level regression tests (round 2) ---------------------------------


def _git(repo, *args, name="A", email="a@x", author_date=None, committer_date=None):
    env = {
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
        "PATH": "/usr/bin:/bin",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }
    if author_date:
        env["GIT_AUTHOR_DATE"] = author_date
    if committer_date:
        env["GIT_COMMITTER_DATE"] = committer_date
    subprocess.run(  # noqa: S603 -- fixed git args on a tmp repo
        ["git", "-C", str(repo), *args],  # noqa: S607 -- fixed git args on a tmp repo
        check=True,
        capture_output=True,
        env=env,
    )


def _sha(repo, ref="HEAD"):
    return subprocess.run(  # noqa: S603 -- fixed git args on a tmp repo
        ["git", "-C", str(repo), "rev-parse", ref],  # noqa: S607 -- fixed git args on a tmp repo
        check=True,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
    ).stdout.strip()


def _make_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "app.py").write_text("x\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    return repo, _sha(repo)


def _run_cli(argv):
    buf, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
        rc = main(argv)
    return rc, buf.getvalue(), err.getvalue()


def test_cli_unreadable_branch_is_unknown_provenance_not_clean(tmp_path):
    repo, base = _make_repo(tmp_path)
    rc, out, _ = _run_cli(
        [
            "--repo",
            str(repo),
            "--branch",
            "nope",
            f"--target=prod={base}",
            "--format",
            "json",
        ]
    )
    assert rc == 0
    (t,) = json.loads(out)["targets"]
    assert t["status"] == "unknown-provenance"
    assert t["commits_unknown"] is True
    assert t["pending"] == []
    rc, text, _ = _run_cli(
        ["--repo", str(repo), "--branch", "nope", f"--target=prod={base}"]
    )
    assert "prod: unknown-provenance" in text
    assert "merged commits: unknown" in text


def test_cli_running_and_release_off_branch_are_unreviewed(tmp_path):
    repo, _base = _make_repo(tmp_path)
    _git(repo, "checkout", "-b", "side")
    (repo / "side.py").write_text("s\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "side-only")
    side = _sha(repo)
    _git(repo, "checkout", "main")
    (repo / "main.py").write_text("m\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "main work")
    rc, out, _ = _run_cli(
        [
            "--repo",
            str(repo),
            "--branch",
            "main",
            f"--target=prod={side}",
            f"--release=prod={side}",
            "--format",
            "json",
        ]
    )
    assert rc == 0
    (t,) = json.loads(out)["targets"]
    assert t["status"] != "up-to-date"
    assert t["unreviewed_running_shas"] == [side]
    assert t["unreviewed_release_shas"] == [side]
    assert [c["sha"] for c in t["pending"]]  # main work not in side ancestry


def test_cli_unknown_release_state_is_not_unreleased(tmp_path):
    repo, base = _make_repo(tmp_path)
    (repo / "new.py").write_text("n\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "new")
    _rc, out, _ = _run_cli(
        [
            "--repo",
            str(repo),
            "--branch",
            "main",
            f"--target=prod={base}",
            "--release=prod=missing",
            "--format",
            "json",
        ]
    )
    (t,) = json.loads(out)["targets"]
    assert t["release_unknown"] is True
    assert t["released_not_running"] == []
    assert t["unreleased_pending"] == []
    _rc, out, _ = _run_cli(
        [
            "--repo",
            str(repo),
            "--branch",
            "main",
            f"--target=prod={base}",
            "--format",
            "json",
        ]
    )
    (t,) = json.loads(out)["targets"]
    assert t["release_unknown"] is True
    assert t["unreleased_pending"] == []
    _, text, _ = _run_cli(
        [
            "--repo",
            str(repo),
            "--branch",
            "main",
            f"--target=prod={base}",
        ]
    )
    assert "release state: unknown" in text


def test_cli_no_ff_merge_attributed_to_author_with_merge_date(tmp_path):
    repo, base = _make_repo(tmp_path)
    _git(repo, "checkout", "-b", "feature")
    (repo / "feat.py").write_text("f\n")
    _git(repo, "add", ".")
    _git(
        repo,
        "commit",
        "-m",
        "feature work",
        name="two",
        email="two@x",
        author_date="2020-01-01T12:00:00+00:00",
        committer_date="2020-01-01T12:00:00+00:00",
    )
    _git(repo, "checkout", "main")
    _git(
        repo,
        "merge",
        "--no-ff",
        "feature",
        "-m",
        "Merge feature",
        name="merger",
        email="m@x",
        author_date="2026-12-28T12:00:00+00:00",
        committer_date="2026-12-28T12:00:00+00:00",
    )
    rc, out, _ = _run_cli(
        [
            "--repo",
            str(repo),
            "--branch",
            "main",
            f"--target=prod={base}",
            "--format",
            "json",
        ]
    )
    assert rc == 0
    (t,) = json.loads(out)["targets"]
    assert len(t["pending"]) == 1
    (pending,) = t["pending"]
    assert pending["owner"] == "two"
    assert pending["merged_at"].startswith("2026-12-28T12:00:00")
    assert {g["owner"] for g in t["groups"]} == {"two"}
    assert t["bundled_risk"]["owners"] == ["two"]


def test_cli_previous_report_round_trip_and_rejects_garbage(tmp_path):
    repo, base = _make_repo(tmp_path)
    (repo / "one.py").write_text("1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "one")
    rc, out, _ = _run_cli(
        [
            "--repo",
            str(repo),
            "--branch",
            "main",
            f"--target=prod={base}",
            "--format",
            "json",
        ]
    )
    assert rc == 0
    prev = tmp_path / "prev.json"
    prev.write_text(out)
    (repo / "two.py").write_text("2\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "two")
    rc, out, _ = _run_cli(
        [
            "--repo",
            str(repo),
            "--branch",
            "main",
            f"--target=prod={base}",
            "--previous-assessment-json",
            str(prev),
            "--format",
            "json",
        ]
    )
    assert rc == 0
    (t,) = json.loads(out)["targets"]
    assert t["previous_assessment_stale"] is True
    _, text, _ = _run_cli(
        [
            "--repo",
            str(repo),
            "--branch",
            "main",
            f"--target=prod={base}",
            "--previous-assessment-json",
            str(prev),
        ]
    )
    assert "previous impact assessment is stale" in text
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"bogus": 1}))
    rc, _, err = _run_cli(
        [
            "--repo",
            str(repo),
            "--branch",
            "main",
            f"--target=prod={base}",
            "--previous-assessment-json",
            str(bad),
        ]
    )
    assert rc == 2
    assert "previous assessment" in err


def test_cli_release_only_off_branch_is_not_up_to_date(tmp_path):
    repo, _base = _make_repo(tmp_path)
    _git(repo, "checkout", "-b", "hot")
    (repo / "hot.py").write_text("h\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "hotfix")
    hot = _sha(repo)
    _git(repo, "checkout", "main")
    (repo / "main.py").write_text("m\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "main work")
    tip = _sha(repo)
    rc, out, _ = _run_cli(
        [
            "--repo",
            str(repo),
            "--branch",
            "main",
            f"--target=prod={tip}",
            f"--release=prod={hot}",
            "--format",
            "json",
        ]
    )
    assert rc == 0
    (t,) = json.loads(out)["targets"]
    assert t["status"] == "unknown-provenance"
    assert t["pending"] == []
    assert t["unreviewed_running_shas"] == []
    assert t["unreviewed_release_shas"] == [hot]
    assert t["bundled_risk"]["risk"] != "none"
    assert t["bundled_risk"]["bundled"] is True


def test_cli_previous_assessment_invalid_when_commits_unknown(tmp_path):
    repo, _base = _make_repo(tmp_path)
    (repo / "one.py").write_text("1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "one")
    tip = _sha(repo)
    rc, out, _ = _run_cli(
        [
            "--repo",
            str(repo),
            "--branch",
            "main",
            f"--target=prod={tip}",
            "--format",
            "json",
        ]
    )
    assert rc == 0
    prev = tmp_path / "prev.json"
    prev.write_text(out)
    rc, out, _ = _run_cli(
        [
            "--repo",
            str(repo),
            "--branch",
            "nope",
            f"--target=prod={tip}",
            "--previous-assessment-json",
            str(prev),
            "--format",
            "json",
        ]
    )
    assert rc == 0
    (t,) = json.loads(out)["targets"]
    assert t["commits_unknown"] is True
    assert t["previous_assessment_valid"] is False
    assert t["previous_assessment_stale"] is True
