"""Publishing contract and execution of the workflow's guest script with stub Docker."""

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
        assert steps[0]["with"] == {"persist-credentials": False}
        assert steps[1]["with"] == {"version": "v2.3.0"}
        assert "qualification/ci/ubuntu-24.04.yaml" in steps[2]["run"]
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
