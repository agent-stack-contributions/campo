"""INT-011 step 1.1: the inside-only list and sorting changed paths.

Everything not on the list is protected. The list is read from the
running checkout (this module as imported), never from a new commit.
"""

import importlib.machinery
import importlib.util
import shutil
import subprocess
from pathlib import Path
from typing import cast

import pytest

from control_plane.sandbox import update_protected
from control_plane.sandbox.update_protected import (
    INSIDE_ONLY_FILES,
    ChangedPath,
    is_protected,
    sort_changed_paths,
)

ROOT = Path(__file__).resolve().parent.parent


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run a fixed git command in a test repository."""
    git = shutil.which("git")
    assert git is not None
    return subprocess.run(  # noqa: S603 -- fixed git command, never model input
        [git, *args], cwd=repo, check=True, capture_output=True, text=True
    )


@pytest.mark.parametrize(
    "path",
    [
        "control_plane/routing/availability.py",
        "control_plane/routing/pauses.py",
        "control_plane/routing/router.py",
        "control_plane/routing/standby.py",
        "control_plane/delivery/pool.py",
        "control_plane/delivery/pr_checklist.py",
        "control_plane/delivery/reconcile.py",
        "control_plane/delivery/routing.py",
        "control_plane/sandbox/doctor.py",
        "control_plane/sandbox/doctor_compute.py",
        "control_plane/sandbox/doctor_experiments.py",
        "control_plane/sandbox/doctor_models.py",
        "control_plane/sandbox/doctor_tools.py",
        "control_plane/sandbox/worker_files.py",
        "docs/guide.md",
        "docs/new-page.md",
        "examples/sandbox/new.yml",
        "tests/test_example.py",
        "components/agent-runtime/hermes/jobs/new-job.py",
        "components/memory/hindsight/README.md",
        "components/README.md",
        "README.md",
        "CHANGELOG.md",
        "CONTRIBUTING.md",
        "AGENTS.md",
    ],
)
def test_listed_paths_are_inside_only(path):
    assert not is_protected(path)


def test_every_listed_file_exists_in_the_checkout():
    """A typo in the list would protect (or unprotect) the wrong file."""
    missing = sorted(path for path in INSIDE_ONLY_FILES if not (ROOT / path).is_file())
    assert missing == []


@pytest.mark.parametrize(
    "path",
    [
        "control_plane/sandbox/upgrade.py",
        "control_plane/sandbox/new_module.py",
        "control_plane/host/cli.py",
        "control_plane/routing/config.py",
        "control_plane/delivery/merge.py",
        "pyproject.toml",
        "mise.toml",
        "requirements.lock",
        ".forgejo/workflows/check.yml",
        "qualification/ci/build.yml",
        "components/build/README.md",
        "components/build/build.sh",
        "components/orchestration/paperclip/image/README.md",
        "components/orchestration/paperclip/cli/README.md",
        "components/agent-runtime/hermes/image/README.md",
        "random.txt",
        "examples/repository/.vale.ini",
        "examples/repository/.vale/styles/plain-english/Acronyms.yml",
        "examples/repository/.vale/styles/config/vocabularies/project/accept.txt",
        "control_plane/sandbox/update_protected.py",
        "tests/test_sandbox_update_protected.py",
        "tests/test_sandbox_update_fetch.py",
        "../escape.py",
        "/absolute/path.py",
        "",
        "docs//double-slash.md",
    ],
)
def test_unlisted_paths_are_protected(path):
    assert is_protected(path)


def test_a_new_file_outside_a_directory_rule_is_protected():
    assert is_protected(
        ChangedPath("control_plane/sandbox/new_module.py", status="added")
    )
    assert is_protected(ChangedPath("new-top-level.txt", status="added"))
    # An exact entry names an existing file, so adding it is not ordinary.
    assert is_protected(ChangedPath("control_plane/routing/router.py", status="added"))


def test_a_new_file_inside_a_directory_rule_is_inside_only():
    assert not is_protected(ChangedPath("docs/new-page.md", status="added"))
    assert not is_protected(ChangedPath("tests/test_new.py", status="added"))


def test_a_symbolic_link_is_protected_even_inside_only():
    assert is_protected(ChangedPath("docs/link.md", is_symlink=True))
    assert is_protected(ChangedPath("docs/link.md", new_mode="120000"))
    assert is_protected(
        ChangedPath(
            "control_plane/routing/router.py", old_mode="100644", new_mode="120000"
        )
    )


def test_a_submodule_is_protected():
    assert is_protected(ChangedPath("docs/vendor", new_mode="160000"))


def test_a_mode_change_is_protected_even_inside_only():
    assert is_protected(
        ChangedPath("docs/guide.md", old_mode="100644", new_mode="100755")
    )
    assert is_protected(
        ChangedPath(
            "control_plane/sandbox/doctor.py", old_mode="100644", new_mode="100755"
        )
    )


def test_a_rename_out_of_a_protected_folder_is_protected():
    assert is_protected(
        ChangedPath(
            "docs/moved.md",
            previous_path="control_plane/sandbox/upgrade.py",
            status="renamed",
        )
    )
    assert is_protected(
        ChangedPath(
            "control_plane/sandbox/upgrade.py",
            previous_path="docs/moved.md",
            status="renamed",
        )
    )


def test_a_rename_between_inside_only_paths_is_inside_only():
    assert not is_protected(
        ChangedPath("docs/new.md", previous_path="docs/old.md", status="renamed")
    )


def test_mappings_use_both_sides_of_a_rename():
    assert is_protected(
        {
            "filename": "docs/moved.md",
            "previous_filename": "control_plane/sandbox/upgrade.py",
            "status": "renamed",
        }
    )
    assert not is_protected({"filename": "docs/new.md", "status": "modified"})


def test_sort_puts_protected_paths_first_in_deterministic_order():
    ordered = sort_changed_paths(
        [
            "docs/z.md",
            "pyproject.toml",
            "control_plane/routing/router.py",
            "control_plane/sandbox/upgrade.py",
            "docs/a.md",
        ]
    )
    assert [item.path for item in ordered] == [
        "control_plane/sandbox/upgrade.py",
        "pyproject.toml",
        "control_plane/routing/router.py",
        "docs/a.md",
        "docs/z.md",
    ]


def test_sort_keeps_a_protected_rename_with_its_new_path():
    ordered = sort_changed_paths(
        [
            ChangedPath("docs/moved.md", status="modified"),
            ChangedPath(
                "docs/also-moved.md",
                previous_path="control_plane/sandbox/upgrade.py",
                status="renamed",
            ),
        ]
    )
    assert ordered[0].path == "docs/also-moved.md"
    assert is_protected(ordered[0])


def test_a_commit_that_edits_the_list_does_not_change_the_result(tmp_path):
    """A candidate checkout may widen its own copy; the running list stands."""
    source = Path(update_protected.__file__).read_text()
    edited = source.replace(
        '"control_plane/sandbox/doctor.py",',
        '"control_plane/sandbox/doctor.py",\n        "control_plane/sandbox/upgrade.py",',
    )
    assert edited != source
    candidate_dir = tmp_path / "candidate"
    candidate_dir.mkdir()
    candidate_file = candidate_dir / "update_protected.py"
    candidate_file.write_text(edited)
    spec = importlib.util.spec_from_loader(
        "candidate_update_protected",
        importlib.machinery.SourceFileLoader(
            "candidate_update_protected", str(candidate_file)
        ),
    )
    assert spec is not None
    candidate = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(candidate)

    # The edited copy sees its own widened list.
    assert not candidate.is_protected("control_plane/sandbox/upgrade.py")
    # The running checkout's list, which the host actually imports, does not.
    assert is_protected("control_plane/sandbox/upgrade.py")
    assert [
        item.path
        for item in sort_changed_paths(
            ["control_plane/sandbox/upgrade.py", "docs/guide.md"]
        )
    ] == [
        "control_plane/sandbox/upgrade.py",
        "docs/guide.md",
    ]


def test_check_image_inputs_are_protected_even_as_changes():
    """The Vale inputs stay protected in every change form, not just as paths."""
    assert is_protected(ChangedPath("examples/repository/.vale.ini", status="modified"))
    assert is_protected(
        ChangedPath("examples/repository/.vale/styles/new.yml", status="added")
    )
    assert is_protected(
        {
            "filename": "examples/repository/.vale.ini",
            "status": "M",
        }
    )
    # The rest of examples/ is still inside-only.
    assert not is_protected("examples/repository/README.md")
    assert not is_protected("examples/sandbox/new.yml")


def test_status_letters_are_normalised_for_changed_paths_too():
    """A ChangedPath gets the same status normalisation as a mapping."""
    assert is_protected(ChangedPath("docs/a.md", status="T"))
    assert is_protected(ChangedPath("control_plane/routing/router.py", status="A"))
    assert is_protected({"filename": "docs/a.md", "status": "T"})
    assert is_protected({"filename": "control_plane/routing/router.py", "status": "A"})
    assert not is_protected(ChangedPath("docs/a.md", status="M"))
    assert not is_protected(ChangedPath("docs/a.md", status=" Modified "))
    assert not is_protected({"filename": "docs/a.md", "status": "m"})


def test_unknown_statuses_fail_closed():
    for status in ("X", "U", "unknown", "", "  "):
        assert is_protected(ChangedPath("docs/a.md", status=status)), status
    assert is_protected({"filename": "docs/a.md", "status": None})
    assert is_protected({"filename": "docs/a.md", "status": 1})


def test_rename_and_copy_need_both_sides_and_directory_rules():
    assert is_protected(ChangedPath("docs/a.md", status="renamed"))
    assert is_protected(ChangedPath("docs/a.md", status="copied"))
    assert is_protected(
        ChangedPath(
            "control_plane/routing/router.py",
            previous_path="docs/a.py",
            status="renamed",
        )
    )
    assert is_protected(
        ChangedPath(
            "control_plane/routing/router.py",
            previous_path="docs/a.py",
            status="copied",
        )
    )
    assert is_protected(
        ChangedPath(
            "docs/b.md",
            previous_path="control_plane/routing/router.py",
            status="renamed",
        )
    )
    assert not is_protected(
        ChangedPath("docs/b.md", previous_path="docs/a.py", status="copied")
    )
    assert is_protected(ChangedPath("docs/a.md", previous_path="docs/b.md"))


def test_a_lone_mode_on_a_non_add_or_delete_is_protected():
    assert is_protected(ChangedPath("docs/new.md", new_mode="100755"))
    assert is_protected(ChangedPath("docs/a.md", old_mode="100644"))
    assert is_protected({"filename": "docs/new.md", "new_mode": "100755"})
    # Additions and deletions legitimately carry only their one side.
    assert not is_protected(
        ChangedPath("docs/new.md", status="added", new_mode="100755")
    )
    assert not is_protected(
        ChangedPath("docs/old.md", status="deleted", old_mode="100644")
    )
    # An addition claiming an old side, or a deletion claiming a new one.
    assert is_protected(
        ChangedPath("docs/new.md", status="added", old_mode="100644", new_mode="100644")
    )
    assert is_protected(
        ChangedPath(
            "docs/old.md", status="deleted", old_mode="100644", new_mode="100644"
        )
    )


def test_unknown_and_integer_modes_fail_closed():
    assert is_protected(ChangedPath("docs/a.md", old_mode="999999", new_mode="100644"))
    assert is_protected(ChangedPath("docs/a.md", old_mode="100664", new_mode="100644"))
    assert is_protected(
        {"filename": "docs/a.md", "status": "modified", "new_mode": 12345}
    )
    # An integer symlink mode is read as octal, not as decimal digits.
    assert is_protected(
        {"filename": "docs/a.md", "status": "modified", "new_mode": 0o120000}
    )
    assert is_protected(ChangedPath("docs/a.md", new_mode=cast("str | None", 0o120000)))
    # An integer regular-file mode is also recognised.
    assert not is_protected(
        ChangedPath(
            "docs/a.md",
            status="modified",
            old_mode=cast("str | None", 0o100644),
            new_mode=cast("str | None", 0o100644),
        )
    )


def test_000000_means_no_side():
    assert not is_protected(
        ChangedPath("docs/new.md", status="added", old_mode="000000", new_mode="100644")
    )
    assert not is_protected(
        ChangedPath(
            "docs/old.md", status="deleted", old_mode="100644", new_mode="000000"
        )
    )


def test_real_git_diff_raw_addition_is_inside_only(tmp_path):
    """Parse real ``git diff --raw`` output instead of hand-written modes."""
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is not installed")
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    (repo / "docs" / "a.md").write_text("old\n")
    _run_git(repo, "init", "-q")
    _run_git(repo, "config", "user.email", "test@test")
    _run_git(repo, "config", "user.name", "test")
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-qm", "init")
    (repo / "docs" / "new.md").write_text("new\n")
    _run_git(repo, "add", "docs/new.md")
    raw = _run_git(repo, "diff", "--raw", "HEAD").stdout.splitlines()
    assert len(raw) == 1
    header, path = raw[0].split("\t", 1)
    fields = header[1:].split()
    assert fields[0] == "000000"
    assert fields[1] == "100644"
    assert fields[4] == "A"
    change = ChangedPath(
        path,
        status=fields[4],
        old_mode=fields[0],
        new_mode=fields[1],
    )
    assert not is_protected(change)
