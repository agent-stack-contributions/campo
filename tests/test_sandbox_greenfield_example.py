"""The greenfield starter example loads, and its two halves stay in step.

`examples/sandbox/greenfield-project.yml` is the sandbox seed, and
`examples/project/` is what the operator copies into their own repository. The
design is only copyable if both parse and agree, so this file loads the sandbox
through the real settings parser and cross-checks the workflow and `.forgejo/`
CODEOWNERS against the delivery settings.
"""

import re
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest
import yaml

from control_plane.sandbox import actions, settings

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples/sandbox"
PROJECT = ROOT / "examples/project"
REVISION = "a" * 40


def load(tmp_path, monkeypatch):
    monkeypatch.setattr(actions, "require_runner_host", lambda conf: conf)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    host = tmp_path / "campo" / "connections.yml"
    host.parent.mkdir()
    host.write_bytes((EXAMPLES / "model-connections.yml").read_bytes())
    sandbox = tmp_path / "work.yml"
    sandbox.write_bytes((EXAMPLES / "greenfield-project.yml").read_bytes())
    return settings.load(sandbox, default_revision=lambda: REVISION)


def test_the_greenfield_example_resolves_like_a_sandbox_seed(tmp_path, monkeypatch):
    loaded = load(tmp_path, monkeypatch)
    assert loaded["model"]["name"] == "your-planning-model"
    assert loaded["agent_models"]["build"]["name"] == "your-coding-model"
    assert loaded["actions"]["repositories"] == ["my-project"]
    # The workflow and the lock stay with the owner, and `.forgejo/**` is first
    # because it can never leave the list.
    assert loaded["delivery"]["owner_gated"] == [".forgejo/**", "requirements.lock"]
    # `autonomous_merge` with no `lead`: the lead defaults to the project lead.
    assert loaded["delivery"]["autonomous_merge"] is True
    assert "lead" not in loaded["delivery"]


def codeowners_patterns():
    text = (PROJECT / ".forgejo/CODEOWNERS").read_text()
    return [
        line.split()[0]
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def test_the_codeowners_covers_every_owner_gated_glob(tmp_path, monkeypatch):
    loaded = load(tmp_path, monkeypatch)
    patterns = codeowners_patterns()
    for glob in loaded["delivery"]["owner_gated"]:
        # Forgejo reads CODEOWNERS as regexes, but `delivery.owner_gated` is a list
        # of globs. Turn each glob into a sample path underneath it and prove one
        # CODEOWNERS rule matches, so the two halves can't drift.
        sample = re.sub(r"\*\*", "nested/", glob).replace("*", "x")
        assert any(re.fullmatch(pattern, sample) for pattern in patterns), (
            f"no CODEOWNERS rule matches owner_gated {glob!r}"
        )


def test_the_project_workflow_checks_on_the_default_branch_trigger():
    workflow = yaml.safe_load((PROJECT / ".forgejo/workflows/check.yml").read_text())
    trigger = workflow.get(True, workflow.get("on"))
    assert "workflow_dispatch" in trigger
    # The command and the lock live in this file, not in the commit under test.
    assert "CHECK_COMMAND" in workflow["env"]
    assert "LOCK" in workflow["env"]
    execute = workflow["jobs"]["execute"]["steps"][0]["run"]
    assert "project" in execute
    assert "--wheels" in execute
    assert "--lock" in execute
    # The network lane stages the wheels the offline lane installs.
    source = workflow["jobs"]["source"]["steps"][0]["run"]
    assert "pip download" in source


def test_the_project_workflow_only_dispatches_on_the_default_branch():
    workflow = yaml.safe_load((PROJECT / ".forgejo/workflows/check.yml").read_text())
    # A hand dispatch runs the file from the dispatched ref, so a branch could
    # carry its own copy; every job refuses anything but the default branch.
    guard = (
        "github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/main'"
    )
    for job in ("source", "execute", "publish"):
        assert workflow["jobs"][job]["if"] == guard


def source_run() -> str:
    workflow = yaml.safe_load((PROJECT / ".forgejo/workflows/check.yml").read_text())
    return cast("str", workflow["jobs"]["source"]["steps"][0]["run"])


def lock_guard() -> str:
    match = re.search(
        r"python3 -I - \"\$CACHE/lock\" <<'LOCK_PY'\n(.*?)\nLOCK_PY\n",
        source_run(),
        re.DOTALL,
    )
    assert match, "the source job runs pip download without a lock guard"
    return match.group(1)


def run_lock_guard(tmp_path: Path, lock_text: str) -> subprocess.CompletedProcess[str]:
    lock = tmp_path / "lock"
    lock.write_text(lock_text)
    return subprocess.run(  # noqa: S603 -- fixed interpreter, synthetic lock text
        [sys.executable, "-I", "-", str(lock)],
        input=lock_guard(),
        text=True,
        capture_output=True,
        check=False,
    )


def test_the_project_workflow_downloads_wheels_without_the_read_token():
    source = source_run()
    # Only prebuilt wheels, so pip never runs an sdist build backend on the lane.
    assert "--only-binary=:all:" in source
    # The lock is candidate data, and `--only-binary` does not hold for a direct
    # reference, so a guard refuses one before pip starts.
    assert "LOCK_PY" in source
    # The read token and its git auth leave the environment before pip runs.
    unset = next(
        line for line in source.splitlines() if line.strip().startswith("unset ")
    )
    for name in ("READ_TOKEN", "GIT_CONFIG_VALUE_0"):
        assert name in unset


def test_the_lock_guard_accepts_hash_pinned_version_pins(tmp_path: Path) -> None:
    digest = "a" * 64
    result = run_lock_guard(
        tmp_path,
        (
            "# generated by pip-compile\n"
            "\n"
            f"requests[socks]==2.31.0 --hash=sha256:{digest}\n"
            f'flask==3.0.0 --hash=sha256:{digest} ; python_version >= "3.9"\n'
        ),
    )
    assert result.returncode == 0, result.stderr


def test_the_lock_guard_accepts_the_generated_multiline_form(tmp_path: Path) -> None:
    """`pip-compile --generate-hashes` and `uv pip compile --generate-hashes` put
    every hash on its own backslash-continued line, so one pin spans several
    physical lines. For a dependency that is conditional the generated line also
    carries a PEP 508 environment marker in front of the hashes. The guard joins
    the continued lines the way pip's requirements parser does and accepts the
    marker, so the lock the README tells the operator to generate is accepted
    rather than refused at its first requirement line.
    """
    digest_a, digest_b = "a" * 64, "b" * 64
    result = run_lock_guard(
        tmp_path,
        (
            "#\n"
            "# This file is autogenerated by pip-compile with Python 3.12\n"
            "# by the following command:\n"
            "#\n"
            "#    pip-compile --generate-hashes\n"
            "#\n"
            "idna==3.21 \\\n"
            f"    --hash=sha256:{digest_a} \\\n"
            f"    --hash=sha256:{digest_b}\n"
            "    # via requests\n"
            "\n"
            # A conditional dependency: pip-compile writes the marker before the
            # first hash, exactly as a real generated lock does.
            'importlib-metadata==6.8.0 ; python_version < "3.10" \\\n'
            f"    --hash=sha256:{digest_a}\n"
            "    # via -r requirements.in\n"
            "\n"
            "requests[socks]==2.32.5 \\\n"
            f"    --hash=sha256:{digest_a}\n"
            "    # via -r requirements.in\n"
        ),
    )
    assert result.returncode == 0, result.stderr


def test_the_lock_guard_accepts_the_repos_own_generated_lock() -> None:
    """The only generated lock in the tree, and the proof that the guard reads
    the real output shape rather than a fixture written to match it."""
    result = subprocess.run(  # noqa: S603 -- fixed interpreter, in-tree lock file
        [sys.executable, "-I", "-", str(ROOT / "requirements.lock")],
        input=lock_guard(),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_the_readme_lock_recipe_matches_the_guard() -> None:
    """The guard refuses pip option lines, so the recipe the README hands the
    operator has to produce a lock without emitted index lines."""
    readme = (PROJECT / "README.md").read_text()
    assert "--no-emit-index-url" in readme
    assert "--no-emit-trusted-host" in readme
    docs = (ROOT / "docs/sandbox.md").read_text()
    assert "backslash-continued" in docs


@pytest.mark.parametrize(
    "line",
    [
        # A direct-reference lock line. pip builds the sdist even under
        # --only-binary=:all:, which is why the lane refuses it before pip runs.
        "evilpkg2 @ file:///tmp/evilpkg2-0.0.2.tar.gz --hash=sha256:{digest}",
        "evilpkg3 @ git+https://example.invalid/evilpkg3.git@main --hash=sha256:{digest}",
        "https://example.invalid/evilpkg4-0.0.4.tar.gz#sha256={digest}",
        "evilpkg5 @ https://example.invalid/evilpkg5-0.0.5.tar.gz --hash=sha256:{digest}",
        "requests==2.31.0",
        "requests==2.31.0 --hash=sha256:{digest} --trusted-host example.invalid",
        # A marker clause is a PEP 508 expression, never a place to hide an
        # option or a URL the lane would then fetch from.
        "requests==2.31.0 ; --index-url https://example.invalid/simple"
        " --hash=sha256:{digest}",
        "requests==2.31.0 ; evil @ file:///tmp/evil-0.0.1.tar.gz"
        " --hash=sha256:{digest}",
        "requests==2.31.0 ;  --hash=sha256:{digest}",
        # An option hidden on a continuation line of an otherwise valid pin.
        "requests==2.31.0 \\\n    --hash=sha256:{digest} \\\n    --trusted-host example.invalid",
        # A direct reference split over a continuation line: joined before the
        # match, so it cannot hide behind the multi-line generated form.
        "evilpkg6 @ file:///tmp/evilpkg6-0.0.6.tar.gz \\\n    --hash=sha256:{digest}",
        "evilpkg7 @ git+https://example.invalid/evilpkg7.git@main \\\n    --hash=sha256:{digest}",
        "-e .",
        "--index-url https://example.invalid/simple",
        "--extra-index-url https://example.invalid/simple",
        "--find-links /tmp/wheels",
        # A comment line ending in a backslash. pip's requirements parser never
        # continues a comment (a line matching `(^|\s+)#`), so the line after it
        # is a live requirement or option, not a continuation to be glued on.
        "# a comment ending in a backslash \\\n--index-url https://example.invalid/simple",
        "# a comment ending in a backslash \\\n"
        "evilpkg8 @ file:///tmp/evilpkg8-0.0.8.tar.gz --hash=sha256:{digest}",
    ],
)
def test_the_lock_guard_refuses_anything_that_is_not_a_hash_pinned_pin(
    tmp_path: Path, line: str
) -> None:
    result = run_lock_guard(tmp_path, line.format(digest="b" * 64) + "\n")
    assert result.returncode != 0
    assert "refusing a lock line" in result.stderr


def test_the_lock_guard_splits_a_comment_ending_in_a_backslash(tmp_path: Path) -> None:
    r"""A comment line is never a continuation. pip's requirements parser
    (`pip._internal.req.req_file.join_lines`) checks `(^|\s+)#` before it
    continues a physical line, so `# note \\` is a standalone comment and the
    next physical line is a live requirement or option. The guard has to split
    them the same way: if it glues the comment to the following line, that line
    is never matched against the pin pattern, and a direct reference reaches pip
    so its sdist build backend runs on the lane the workflow documents as never
    running one.
    """
    digest = "a" * 64
    # The comment does not swallow the pin that follows it: still accepted.
    accepted = run_lock_guard(
        tmp_path,
        "# a comment ending in a backslash \\\n"
        f"requests==2.31.0 --hash=sha256:{digest}\n",
    )
    assert accepted.returncode == 0, accepted.stderr
    # The comment does not swallow the line that follows it: still refused.
    for live in (
        f"evilpkg8 @ file:///tmp/evilpkg8-0.0.8.tar.gz --hash=sha256:{digest}",
        "--index-url https://example.invalid/simple",
    ):
        refused = run_lock_guard(
            tmp_path, f"# a comment ending in a backslash \\\n{live}\n"
        )
        assert refused.returncode != 0, live
        assert "refusing a lock line" in refused.stderr
