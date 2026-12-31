"""The offline check workflow: Campo lanes only, no remote actions, fixture contract."""

import http.server
import json
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any, ClassVar, cast

import pytest
import yaml

from control_plane.sandbox import actions

WORKFLOW = Path(".forgejo/workflows/check.yml")
STARTER = Path("examples/repository/.forgejo/workflows/docs.yml")
FIXTURE = Path("qualification/ci/native-delivery.fixture.yaml")


def text() -> str:
    return WORKFLOW.read_text()


def document() -> dict[Any, Any]:
    return cast("dict[Any, Any]", yaml.safe_load(text()))


def trigger() -> dict[str, Any]:
    # YAML reads the unquoted `on` key as the boolean True.
    return cast("dict[str, Any]", document()[True])


def jobs() -> dict[str, Any]:
    return cast("dict[str, Any]", document()["jobs"])


def steps(job: str) -> list[dict[str, Any]]:
    return cast("list[dict[str, Any]]", jobs()[job]["steps"])


def scripts(job: str) -> str:
    return "\n".join(step.get("run", "") for step in steps(job))


def volumes(job: str) -> tuple[str, ...]:
    return tuple(jobs()[job].get("container", {}).get("volumes", ()))


def test_the_check_workflow_ships_in_the_protected_actions_directory():
    assert WORKFLOW.is_file()
    assert WORKFLOW.parent == Path(".forgejo/workflows")


def test_the_check_workflow_runs_no_remote_action():
    assert actions.audit_workflow(str(WORKFLOW), text()) == []

    def keys(node: Any) -> list[str]:
        if isinstance(node, dict):
            found = [str(key) for key in node]
            for value in node.values():
                found += keys(value)
            return found
        if isinstance(node, list):
            return [name for item in node for name in keys(item)]
        return []

    assert "uses" not in keys(document())


@pytest.mark.parametrize("job", ["source", "execute", "publish"])
def test_every_job_targets_a_campo_lane(job):
    assert jobs()[job]["runs-on"] in set(actions.LABELS)


def test_the_offline_lane_checks_the_exact_head_without_a_credential():
    offline = jobs()["execute"]
    assert offline["runs-on"] == "campo-offline"
    assert offline["needs"] == "source"
    assert offline["env"] == {"GITHUB_TOKEN": "", "FORGEJO_TOKEN": ""}
    assert document()["env"]["CHECK"] == "/opt/campo-check/bin/campo-check"
    run = scripts("execute")
    assert '"$CHECK" run "$HEAD" --source "$CACHE/repo"' in run
    assert '--output "$CACHE/report.json"' in run
    assert "secrets" not in run


def test_the_workflow_checks_the_pull_request_head_and_nothing_else():
    head = "${{ github.event.pull_request.head.sha || github.sha }}"
    assert document()["env"]["HEAD"] == head
    assert "pull_request_target" in trigger()


def test_the_workflow_also_checks_main_after_every_merge():
    assert trigger()["push"] == {"branches": ["main"]}


def test_a_freshly_imported_main_can_be_checked_by_hand():
    # CAM-243: a Runner dispatches the workflow once on a fresh import, so the
    # head of `main` gets a status with no push or pull request to trigger one.
    assert "workflow_dispatch" in trigger()


def test_a_hand_dispatch_only_runs_on_the_default_branch():
    # CAM-243: `workflow_dispatch` executes the file from the ref it is dispatched
    # on, so a branch could carry its own edited copy and run candidate-chosen
    # steps with the read and verifier tokens. Every job refuses a dispatch that is
    # not on the default branch; the condition reads the event's ref, not the file.
    guard = (
        "github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/main'"
    )
    for job in ("source", "execute"):
        assert jobs()[job]["if"] == guard
    # Publish additionally requires every upstream job to have succeeded, so
    # a cancelled (or failed) upstream run cannot post a status.
    assert jobs()["publish"]["if"] == f"success() && ({guard})"


def test_the_lan_lane_posts_campo_check_with_the_verifier_token():
    publish = jobs()["publish"]
    assert publish["runs-on"] == "campo-lan"
    assert sorted(publish["needs"]) == ["execute", "source"]
    run = scripts("publish")
    assert actions.CHECK in run
    assert "/statuses/" in run
    references = [
        value for step in publish["steps"] for value in (step.get("env") or {}).values()
    ]
    assert "${{ secrets.VERIFIER_TOKEN }}" in references


def test_the_lanes_share_one_per_run_volume():
    for job in ("source", "execute", "publish"):
        assert volumes(job) == volumes("source")
        assert len(volumes(job)) == 1
    assert "${{ github.run_id }}" in volumes("source")[0]


def test_the_source_job_exports_full_history_for_the_check():
    run = scripts("source")
    assert "fetch" in run
    assert "--depth" not in run
    assert "$GITHUB_OUTPUT" in run


def test_the_workflow_keeps_least_privilege_and_cancels_only_same_pr():
    assert document()["permissions"] == {"contents": "read"}
    concurrency = document()["concurrency"]
    # pull_request_target runs are grouped by PR number and cancel the
    # older run for that PR; push and workflow_dispatch fall back to the
    # shared group and never cancel. Distinct PRs are no longer held by
    # one workflow-level lock; the capacity-1 lane daemons still serialise
    # jobs on each lane.
    assert concurrency["group"] == (
        "${{ github.event_name == 'pull_request_target' && "
        "format('campo-check-pr-{0}', github.event.pull_request.number) || "
        "'campo-check' }}"
    )
    assert concurrency["cancel-in-progress"] == (
        "${{ github.event_name == 'pull_request_target' }}"
    )
    # The publish job still needs both upstream jobs, and its condition
    # requires success(), so a cancelled run cannot post a status.
    assert sorted(jobs()["publish"]["needs"]) == ["execute", "source"]
    assert jobs()["publish"]["if"] == (
        "success() && (github.event_name != 'workflow_dispatch' || "
        "github.ref == 'refs/heads/main')"
    )


def test_the_check_workflow_matches_the_fixture_contract():
    fixture = yaml.safe_load(FIXTURE.read_text())
    offline = fixture["jobs"]["execute"]
    assert offline["runs-on"] == "native-offline"
    for name in ("GITHUB_TOKEN", "FORGEJO_TOKEN"):
        assert offline["env"][name] == ""
        assert jobs()["execute"]["env"][name] == offline["env"][name]
    assert fixture["jobs"]["source"]["runs-on"] == "native-lan"
    assert jobs()["source"]["runs-on"] == "campo-lan"


def test_the_check_workflow_has_no_long_line_and_uses_the_repo_style():
    for number, line in enumerate(text().splitlines(), start=1):
        assert len(line) <= 160, f"{WORKFLOW}:{number} is over the yamllint limit"


def test_the_check_workflow_passes_the_repo_yamllint():
    yamllint = shutil.which("yamllint")
    if yamllint is None:
        pytest.skip("yamllint is not installed")
    subprocess.run(  # noqa: S603 -- fixed repo linter over a tracked file
        [yamllint, "--config-file", ".yamllint", str(WORKFLOW)],
        check=True,
    )


def test_the_offline_lane_also_checks_the_docs_unless_switched_off():
    docs = next(step for step in steps("execute") if step.get("id") == "docs")
    assert '"$CHECK" docs "$HEAD" --source "$CACHE/repo"' in docs["run"]
    assert f'"${{{actions.DOCS_SWITCH}:-on}}" = off' in docs["run"]
    assert jobs()["execute"]["outputs"]["docs"] == "${{ steps.docs.outputs.exit }}"
    assert "secrets" not in docs["run"]


def publish_script(workflow: Path = WORKFLOW) -> str:
    publish = yaml.safe_load(workflow.read_text())["jobs"]["publish"]["steps"]
    return str(next(step["run"] for step in publish if "/statuses/" in step["run"]))


class StatusServer(http.server.BaseHTTPRequestHandler):
    posted: ClassVar[list[dict[str, Any]]] = []
    #: Remaining 500 answers to hand out per context, for retry tests.
    fail_next: ClassVar[dict[str, int]] = {}

    def do_POST(self) -> None:
        size = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(size))
        if StatusServer.fail_next.get(body["context"], 0):
            StatusServer.fail_next[body["context"]] -= 1
            self.send_response(500)
            self.end_headers()
            return
        StatusServer.posted.append(body | {"path": self.path})
        self.send_response(201)
        self.end_headers()

    def log_message(self, *args: Any) -> None:
        return


def publish(
    tmp_path: Path,
    workflow: Path = WORKFLOW,
    fail: dict[str, int] | None = None,
    **outputs: str,
) -> list[tuple[str, str]]:
    """Run the real publish script against a local stand-in for the status API."""
    StatusServer.posted = []
    StatusServer.fail_next = dict(fail or {})
    server = http.server.HTTPServer(("127.0.0.1", 0), StatusServer)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    script = tmp_path / "publish.sh"
    script.write_text(publish_script(workflow))
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "ORIGIN": f"http://127.0.0.1:{server.server_port}",
        "REPOSITORY": "team/project",
        "HEAD": "a" * 40,
        "VERIFIER_TOKEN": "test-token",
        "NO_PROXY": "*",
    } | outputs
    try:
        subprocess.run(["bash", str(script)], env=env, check=True, capture_output=True)  # noqa: S603, S607
    finally:
        server.shutdown()
        thread.join()
    assert all(
        item["path"] == f"/api/v1/repos/team/project/statuses/{'a' * 40}"
        for item in StatusServer.posted
    )
    return [(item["context"], item["state"]) for item in StatusServer.posted]


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
@pytest.mark.parametrize(
    ("outputs", "posted"),
    [
        (
            {"EXIT": "0", "DOCS": "0"},
            [(actions.CHECK, "success"), (actions.DOCS, "success")],
        ),
        (
            {"EXIT": "0", "DOCS": "1"},
            [(actions.CHECK, "success"), (actions.DOCS, "failure")],
        ),
        (
            {"EXIT": "1", "DOCS": "3"},
            [(actions.CHECK, "failure"), (actions.DOCS, "error")],
        ),
        ({"EXIT": "0", "DOCS": "off"}, [(actions.CHECK, "success")]),
        (
            {"EXIT": "", "DOCS": "", actions.DOCS_SWITCH: "off"},
            [(actions.CHECK, "error")],
        ),
    ],
)
def test_publish_posts_docs_as_its_own_context(tmp_path, outputs, posted):
    """A docs result never changes campo/check, and `off` posts no campo/docs."""
    assert publish(tmp_path, **outputs) == posted


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_publish_retries_a_transient_failure_on_the_second_status(tmp_path):
    """A 500 on campo/docs retries that post instead of half-posting the pair."""
    assert publish(tmp_path, EXIT="0", DOCS="0", fail={"campo/docs": 1}) == [
        (actions.CHECK, "success"),
        (actions.DOCS, "success"),
    ]


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_publish_fails_loudly_when_a_status_stays_down(tmp_path):
    """Retries exhausted: the job fails instead of reporting a posted pair."""
    with pytest.raises(subprocess.CalledProcessError):
        publish(tmp_path, EXIT="0", DOCS="0", fail={"campo/docs": 3})
    assert [(item["context"], item["state"]) for item in StatusServer.posted] == [
        (actions.CHECK, "success")
    ]


def starter() -> dict[Any, Any]:
    return cast("dict[Any, Any]", yaml.safe_load(STARTER.read_text()))


def test_the_starter_docs_workflow_passes_the_campo_workflow_audit():
    assert actions.audit_workflow(str(WORKFLOW), STARTER.read_text()) == []
    assert not re.search(r"^\s*(- )?uses:", STARTER.read_text(), re.MULTILINE)
    for name, job in starter()["jobs"].items():
        assert job["runs-on"] in set(actions.LABELS), name
        volume = job["container"]["volumes"]
        assert volume == ["campo-check-docs-${{ github.run_id }}:/cache"]
    assert starter()["concurrency"]["group"] != document()["concurrency"]["group"]
    assert starter()["permissions"] == {"contents": "read"}
    assert starter()[True] == trigger()


def test_the_starter_shares_the_fetch_and_docs_steps_with_campo():
    """The starter runs the same exact-commit fetch and docs step, never `run`."""
    ours = starter()["jobs"]
    assert ours["source"]["steps"][0]["env"] == steps("source")[0]["env"]
    fetch = ours["source"]["steps"][0]["run"].replace('"$CACHE/docs.json"', "")
    assert "git --git-dir" in fetch
    for line in steps("source")[0]["run"].splitlines():
        if "git" in line or "HEAD" in line:
            assert line in fetch
    docs = next(step for step in steps("execute") if step.get("id") == "docs")
    assert ours["execute"]["steps"] == [docs]
    assert ours["execute"]["env"] == {"GITHUB_TOKEN": "", "FORGEJO_TOKEN": ""}
    assert '"$CHECK" run' not in STARTER.read_text()


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
@pytest.mark.parametrize(
    ("outputs", "posted"),
    [
        ({"DOCS": "0"}, [(actions.DOCS, "success")]),
        ({"DOCS": "1"}, [(actions.DOCS, "failure")]),
        ({"DOCS": ""}, [(actions.DOCS, "error")]),
        ({"DOCS": "off"}, []),
        ({"DOCS": "", actions.DOCS_SWITCH: "off"}, []),
    ],
)
def test_the_starter_posts_only_campo_docs(tmp_path, outputs, posted):
    assert publish(tmp_path, STARTER, **outputs) == posted


def test_the_starter_passes_the_repo_yamllint():
    yamllint = shutil.which("yamllint")
    if yamllint is None:
        pytest.skip("yamllint is not installed")
    subprocess.run(  # noqa: S603 -- fixed repo linter over a tracked file
        [yamllint, "--config-file", ".yamllint", str(STARTER)],
        check=True,
    )


PROJECT = Path("examples/project/.forgejo/workflows/check.yml")


def test_measurement_counts_only_patch_bytes_to_exact_head(tmp_path):
    step = steps("source")[-1]
    assert step["if"] == "github.event_name == 'pull_request_target'"
    assert step["continue-on-error"] is True
    assert step["env"] == {"BASE": "${{ github.event.pull_request.base.ref }}"}
    for workflow in (STARTER, PROJECT):
        assert (
            yaml.safe_load(workflow.read_text())["jobs"]["source"]["steps"][-1] == step
        )

    def git(*args):
        return subprocess.check_output(  # noqa: S603
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],  # noqa: S607
            cwd=tmp_path,
        )

    git("init", "-b", "target")
    git("commit", "--allow-empty", "-m", "base")
    git("switch", "-c", "topic")
    (tmp_path / "patch").write_text("caf\u00e9\n")
    git("add", "patch")
    git("commit", "-m", "topic")
    head = git("rev-parse", "HEAD").decode().strip()
    expected = len(git("diff", "target", head))
    git("switch", "target")
    (tmp_path / "other").write_text("unrelated")
    git("add", "other")
    git("commit", "-m", "advance target")
    git("clone", "--bare", ".", "repo")
    output = tmp_path / "output"
    env = {
        "CACHE": str(tmp_path),
        "HEAD": head,
        "BASE": "target",
        "GITHUB_OUTPUT": str(output),
    }
    subprocess.run(["bash", "-c", step["run"]], env=env, check=True)  # noqa: S603, S607
    assert output.read_text() == f"bytes={expected}\n"


@pytest.mark.parametrize("workflow", [WORKFLOW, PROJECT, STARTER])
@pytest.mark.parametrize(
    ("count", "settings", "expected"),
    [
        (69999, {}, ("success", "warn above 70 KB")),
        (70000, {}, ("success", "warn above 70 KB")),
        (70001, {}, ("success", "Warning:")),
        (85000, {"CAMPO_SIZE_FAIL_KB": "85"}, ("success", "Warning:")),
        (85001, {"CAMPO_SIZE_FAIL_KB": "85"}, ("failure", "fail above 85 KB")),
        (50001, {"CAMPO_SIZE_WARN_KB": "50"}, ("success", "Warning:")),
        (90000, {"CAMPO_SIZE_CHECK": "off"}, (None, "")),
    ],
)
def test_advisory_size_status(tmp_path, workflow, count, settings, expected):
    state, message = expected
    posted = publish(
        tmp_path, workflow, EXIT="0", DOCS="0", PATCH_BYTES=str(count), **settings
    )
    if workflow != STARTER:
        assert ("campo/check", "success") in posted
    if not state:
        assert all(context != "campo/size" for context, _ in posted)
        return
    assert posted[-1] == ("campo/size", state)
    description = StatusServer.posted[-1]["description"]
    assert str(count) in description
    assert message in description
    assert ("Split modules" in description) == (
        state == "failure" or message == "Warning:"
    )


def test_failed_measurement_omits_bytes_output(tmp_path):
    step = steps("source")[-1]
    assert step["continue-on-error"] is True
    output = tmp_path / "output"
    env = {
        "CACHE": str(tmp_path),
        "HEAD": "0" * 40,
        "BASE": "missing",
        "GITHUB_OUTPUT": str(output),
    }
    result = subprocess.run(["bash", "-c", step["run"]], env=env, check=False)  # noqa: S603, S607
    assert result.returncode != 0
    assert not output.exists() or output.read_text() == ""


@pytest.mark.parametrize("workflow", [WORKFLOW, PROJECT, STARTER])
def test_empty_patch_bytes_omits_size_status(tmp_path, workflow):
    posted = publish(tmp_path, workflow, EXIT="0", DOCS="0", PATCH_BYTES="")
    if workflow != STARTER:
        assert ("campo/check", "success") in posted
    if workflow != PROJECT:
        assert ("campo/docs", "success") in posted
    assert all(context != "campo/size" for context, _ in posted)


@pytest.mark.parametrize("workflow", [WORKFLOW, PROJECT, STARTER])
def test_failed_size_status_post_still_succeeds(tmp_path, workflow):
    posted = publish(
        tmp_path,
        workflow,
        fail={"campo/size": 3},
        EXIT="0",
        DOCS="0",
        PATCH_BYTES="70001",
    )
    if workflow != STARTER:
        assert ("campo/check", "success") in posted
    if workflow != PROJECT:
        assert ("campo/docs", "success") in posted
    assert all(context != "campo/size" for context, _ in posted)
