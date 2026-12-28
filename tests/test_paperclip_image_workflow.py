"""Publishing contract and execution of the workflow's guest script with stub Docker."""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(".github/workflows/images.yml")
REGISTRY = "ghcr.io/henss/campo"
NAMES = ("paperclip-reporting-line", "hermes-standing", "hermes-managed")
REPO = f"{REGISTRY}/{NAMES[0]}"
PIN = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
INPUTS = "c" * 64
TAG = f"{REPO}:inputs-{INPUTS[:12]}"
TAGS = [f"{REGISTRY}/{name}:inputs-{INPUTS[:12]}" for name in NAMES]


def test_only_paperclip_inputs_trigger_prs_and_main_pushes() -> None:
    triggers = yaml.safe_load(WORKFLOW.read_text())["on"]
    event = {
        "branches": ["main"],
        "paths": [
            "components/build/pins.env",
            "qualification/evidence/pin-keys",
            "components/build/build.sh",
            "components/orchestration/paperclip/image/**",
            "components/agent-runtime/hermes/image/**",
            "components/agent-runtime/hermes/deploy/hermes-gateway.json",
            ".github/workflows/images.yml",
        ],
    }
    assert triggers == {
        "pull_request": event,
        "push": event,
        "workflow_dispatch": {},
    }


def test_publish_credentials_are_only_available_on_upstream_main_pushes() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    assert workflow["permissions"] == {}
    assert set(workflow["jobs"]) == {"verify", "publish"}
    verify, publish = (workflow["jobs"][job] for job in ("verify", "publish"))
    assert verify["permissions"] == {"contents": "read"}
    assert verify["if"] == "github.event_name == 'pull_request'"
    assert publish["permissions"] == {"contents": "read", "packages": "write"}
    assert publish["if"] == (
        "(github.event_name == 'push' || github.event_name == 'workflow_dispatch')"
        " && github.ref == 'refs/heads/main' && github.repository == 'henss/campo'"
    )
    for job in (verify, publish):
        assert job["runs-on"] == "ubuntu-24.04"
        steps = job["steps"]
        assert steps[0]["with"] == {"persist-credentials": False, "fetch-depth": 0}
        assert "git archive" in steps[1]["run"]
        assert "Validated" in steps[1]["run"]
        assert steps[2]["with"] == {"version": "v2.3.0"}
        assert "qualification/ci/ubuntu-24.04.yaml" in steps[3]["run"]
        assert all(
            re.fullmatch(r"[^@]+@[a-f0-9]{40}", step["uses"])
            for step in steps
            if "uses" in step
        )
        assert [step["env"] for step in steps if "env" in step] == [
            {"GHCR_TOKEN": "${{ secrets.GITHUB_TOKEN }}"}
        ]
        login = next(step for step in steps if "env" in step)
        assert (
            login["if"]
            == "github.event_name == 'push' || github.event_name == 'workflow_dispatch'"
        )
        assert "docker login ghcr.io" in login["run"]
        assert "--password-stdin" in login["run"]


PINS = Path("components/build/pins.env")
KEYS = Path("qualification/evidence/pin-keys")


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(  # noqa: S603 -- disposable local repository
        ["/usr/bin/git", *args], cwd=repo, text=True
    ).strip()


def commit(repo: Path) -> str:
    git(repo, "add", "components", "qualification")
    git(repo, "commit", "-qm", "fixture")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def candidate(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.org")
    for path in (PINS, KEYS):
        (tmp_path / path).parent.mkdir(parents=True)
        (tmp_path / path).write_bytes(path.read_bytes())
    return tmp_path


def validate(
    repo: Path, base: str = "", *, head: str = "HEAD"
) -> subprocess.CompletedProcess[str]:
    job = "verify" if base else "publish"
    step = yaml.safe_load(WORKFLOW.read_text())["jobs"][job]["steps"][1]
    event = repo / "event.json"
    pr = {"base": {"sha": base}, "head": {"sha": git(repo, "rev-parse", head)}}
    event.write_text(json.dumps({"pull_request": pr}))
    return subprocess.run(  # noqa: S603 -- run only the workflow validation step
        ["/bin/bash", "-c", step["run"]],
        cwd=repo,
        env={
            "PATH": os.environ["PATH"],
            "RUNNER_TEMP": str(repo),
            "GITHUB_EVENT_NAME": "pull_request" if base else "push",
            "GITHUB_EVENT_PATH": str(event),
        },
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "replacement",
    [
        "UV_VERSION=1\nf() { :; }",
        "UV_VERSION=$(id)",
        "UV_VERSION=1\nPATH=/bin",
        "UV_VERSION=1\nUV_VERSION=2",
        "UV_VERSION=1\rPATH=/bin",
        "",
    ],
    ids=["function", "substitution", "PATH", "duplicate", "carriage-return", "missing"],
)
def test_reject_bad_pins_before_login(candidate: Path, replacement: str) -> None:
    base = commit(candidate)
    pins = candidate / PINS
    pins.write_text(re.sub(r"(?m)^UV_VERSION=.*$", replacement, pins.read_text()))
    commit(candidate)
    for ref in (base, ""):
        result = validate(candidate, ref)
        assert result.returncode != 0
        assert "pins.env" in result.stderr


@pytest.mark.parametrize(
    "change", ["deleted", "shortened", "duplicate", "malformed", "symlink", "excluded"]
)
def test_verify_rejects_bad_archived_keys(candidate: Path, change: str) -> None:
    base = commit(candidate)
    keys = candidate / KEYS
    if change == "deleted":
        keys.unlink()
    elif change == "shortened":
        keys.write_text(keys.read_text().replace("UV_VERSION\n", ""))
    elif change == "duplicate":
        keys.write_text(keys.read_text() + "UV_VERSION\n")
    elif change == "malformed":
        keys.write_text(keys.read_text().replace("UV_VERSION", "UV-VERSION"))
    elif change == "symlink":
        keys.rename(keys.with_name("other"))
        keys.symlink_to("other")
    else:
        (keys.parent / ".gitattributes").write_text("pin-keys export-ignore\n")
    commit(candidate)
    result = validate(candidate, base)
    assert result.returncode != 0
    assert "pin-keys" in result.stderr


def test_first_list_must_match_base_pins(candidate: Path) -> None:
    (candidate / KEYS).unlink()
    base = commit(candidate)
    (candidate / KEYS).write_bytes(KEYS.read_bytes())
    commit(candidate)
    for ref in (base, ""):
        result = validate(candidate, ref)
        assert result.returncode == 0, result.stderr
    (candidate / KEYS).write_text(KEYS.read_text() + "PATH\n")
    (candidate / PINS).write_text(PINS.read_text() + "PATH=/bin\n")
    commit(candidate)
    assert "Initial pin-keys" in validate(candidate, base).stderr


def add_pin(repo: Path) -> None:
    (repo / PINS).write_text(PINS.read_text() + "NEWTOOL_SHA256=abc\n")
    (repo / KEYS).write_text(KEYS.read_text() + "NEWTOOL_SHA256\n")


@pytest.mark.parametrize("change", ["add", "remove"])
def test_verify_rejects_key_changes_but_publish_uses_main(
    candidate: Path, change: str
) -> None:
    base = commit(candidate)
    if change == "add":
        add_pin(candidate)
    else:
        (candidate / PINS).write_text(
            re.sub(r"(?m)^UV_VERSION=.*\n", "", PINS.read_text())
        )
        (candidate / KEYS).write_text(KEYS.read_text().replace("UV_VERSION\n", ""))
    commit(candidate)
    result = validate(candidate, base)
    assert result.returncode != 0
    assert (
        f"pin keys differ from the trusted list at merge base {base}" in result.stderr
    )
    assert "CAM-1169" in result.stderr
    result = validate(candidate)
    assert result.returncode == 0, result.stderr


def test_verify_test_merge_after_target_adds_key(candidate: Path) -> None:
    common = commit(candidate)
    (candidate / PINS).write_text("# comment\n" + PINS.read_text())
    head = commit(candidate)
    git(candidate, "checkout", "-q", common)
    add_pin(candidate)
    target = commit(candidate)
    git(candidate, "merge", "-q", "--no-edit", head)
    result = validate(candidate, target, head=head)
    assert result.returncode != 0
    assert f"trusted list at merge base {common}" in result.stderr
    assert "update your branch" in result.stderr
    # Once the PR incorporates the target, the new list is trusted.
    result = validate(candidate, target)
    assert result.returncode == 0, result.stderr


def executable(file: Path, script: str) -> None:
    file.write_text("#!/bin/bash\nset -eu\n" + script)
    file.chmod(0o755)


@pytest.fixture
def guest(tmp_path: Path) -> Path:
    build = tmp_path / "components/build"
    build.mkdir(parents=True)
    (build / "pins.env").write_text(
        f"CAMPO_IMAGE_REGISTRY={REGISTRY}\n"
        f"CAMPO_PAPERCLIP_REPORTING_LINE_IMAGE={PIN}\n"
        f"CAMPO_PAPERCLIP_REPORTING_LINE_INPUTS={INPUTS}\n"
        "CAMPO_PAPERCLIP_REPORTING_LINE_PUBLISHED=1\n"
        f"CAMPO_HERMES_STANDING_IMAGE={PIN}\n"
        f"CAMPO_HERMES_STANDING_INPUTS={INPUTS}\n"
        "CAMPO_HERMES_STANDING_PUBLISHED=1\n"
        f"CAMPO_HERMES_MANAGED_IMAGE={PIN}\n"
        f"CAMPO_HERMES_MANAGED_INPUTS={INPUTS}\n"
        "CAMPO_HERMES_MANAGED_PUBLISHED=1\n"
    )
    executable(build / "build.sh", 'echo "build $*" >> calls\n')
    executable(
        tmp_path / "docker",
        """echo "docker $*" >> calls
case "$*" in
    "buildx imagetools inspect "*@sha256:*) exit "$MISS" ;;
    "info --format {{.ServerVersion}}") echo 29.10.0 ;;
    "info --format {{.DriverStatus}}") echo io.containerd.snapshotter.v1 ;;
    "buildx version") echo 'github.com/docker/buildx v0.39.1' ;;
    "buildx inspect --bootstrap") echo 'BuildKit version: v0.35.0' ;;
    "image inspect --format {{.Id}} "*) echo "$BUILT" ;;
    "push "*) ;;
    "buildx imagetools inspect --format {{.Manifest.Digest}} "*) echo "$PUBLISHED" ;;
    *) exit 99 ;;
esac
""",
    )
    return tmp_path


def run_guest(
    guest: Path, mode: str, *, miss: bool, built: str, published: str
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["publish"]["steps"]
    script = next(step["run"] for step in steps if "<<'BASH'" in step.get("run", ""))
    launcher, body = script.split("<<'BASH'\n", 1)
    assert "limactl shell --workdir=/tmp/candidate paperclip-image" in launcher
    result = subprocess.run(  # noqa: S603 -- fixed shell, tracked script, stub CLI
        ["/bin/bash", "-s", "--", mode],
        input=body.removesuffix("BASH\n"),
        cwd=guest,
        env={
            "PATH": f"{guest}:{os.environ['PATH']}",
            "MISS": str(int(miss)),
            "BUILT": built,
            "PUBLISHED": published,
        },
        text=True,
        capture_output=True,
        check=False,
    )
    return result, (guest / "calls").read_text().splitlines()


@pytest.mark.parametrize("mode", ["push", "workflow_dispatch"])
def test_existing_registry_digest_skips_the_build_and_push(
    guest: Path, mode: str
) -> None:
    result, calls = run_guest(guest, mode, miss=False, built=OTHER, published=OTHER)
    assert result.returncode == 0, result.stderr
    assert not any(call.startswith(("build ", "docker push ")) for call in calls)
    for name in NAMES:
        assert f"docker buildx imagetools inspect {REGISTRY}/{name}@{PIN}" in calls
    assert "skipping build and push" in result.stdout


@pytest.mark.parametrize("mode", ["push", "workflow_dispatch", "pull_request"])
def test_only_main_pushes_a_matching_digest(guest: Path, mode: str) -> None:
    result, calls = run_guest(guest, mode, miss=True, built=PIN, published=PIN)
    assert result.returncode == 0, result.stderr
    assert f"build paperclip reporting-line {TAGS[0]}" in calls
    assert f"build hermes baseline {TAGS[1]}" in calls
    assert f"build hermes managed {TAGS[2]}" in calls
    assert f"Pinned manifest: {PIN}" in result.stdout
    assert f"Built manifest: {PIN}" in result.stdout
    assert f"paperclip-reporting-line inputs: {INPUTS}" in result.stdout
    pushes = [call for call in calls if call.startswith("docker push ")]
    if mode in {"push", "workflow_dispatch"}:
        assert pushes == [f"docker push {tag}" for tag in TAGS]
        assert (
            calls[-1]
            == f"docker buildx imagetools inspect --format {{{{.Manifest.Digest}}}} {TAGS[-1]}"
        )
        assert f"Published paperclip-reporting-line manifest: {PIN}" in result.stdout
    else:
        assert not pushes
        assert not any("imagetools" in call for call in calls)


def test_local_digest_mismatch_fails_before_push(guest: Path) -> None:
    result, calls = run_guest(guest, "push", miss=True, built=OTHER, published=PIN)
    assert result.returncode == 1
    assert f"Built manifest: {OTHER}" in result.stdout
    assert "nothing pushed" in result.stderr
    assert not any(call.startswith("docker push ") for call in calls)


def test_registry_digest_mismatch_fails_after_push(guest: Path) -> None:
    result, calls = run_guest(guest, "push", miss=True, built=PIN, published=OTHER)
    assert result.returncode == 1
    assert f"docker push {TAG}" in calls
    assert "does not resolve to the pinned manifest" in result.stderr
