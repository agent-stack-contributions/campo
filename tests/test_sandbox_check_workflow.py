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

    def do_POST(self) -> None:
        size = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(size))
        StatusServer.posted.append(body | {"path": self.path})
        self.send_response(201)
        self.end_headers()

    def log_message(self, *args: Any) -> None:
        return


def publish(
    tmp_path: Path, workflow: Path = WORKFLOW, **outputs: str
) -> list[tuple[str, str]]:
    """Run the real publish script against a local stand-in for the status API."""
    StatusServer.posted = []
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


def diagnostics_script(step_id: str) -> str:
    step = next(step for step in steps("execute") if step.get("id") == step_id)
    return str(step["run"])


def run_diagnostics(tmp_path: Path, step_id: str, files: dict[str, str]) -> str:
    """Run one diagnostics step against fixture report files on $CACHE."""
    for name, body in files.items():
        (tmp_path / name).write_text(body)
    script = tmp_path / f"{step_id}.sh"
    script.write_text(diagnostics_script(step_id))
    result = subprocess.run(  # noqa: S603
        ["/bin/bash", str(script)],
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "CACHE": str(tmp_path)},
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def test_execute_prints_diagnostics_only_when_the_check_is_red():
    check = next(
        step for step in steps("execute") if step.get("id") == "check-diagnostics"
    )
    docs = next(
        step for step in steps("execute") if step.get("id") == "docs-diagnostics"
    )
    assert check["if"] == "steps.check.outputs.exit == '1'"
    assert docs["if"] == "steps.docs.outputs.exit == '1'"
    # A diagnostics crash must not skip `publish` or the other check, so both
    # steps keep going even when they fail.
    assert check["continue-on-error"] is True
    assert docs["continue-on-error"] is True
    assert '"$CACHE/report.json"' in check["run"]
    assert '"$CACHE/docs.json"' in docs["run"]
    assert "secrets" not in check["run"] + docs["run"]
    # The diagnostics run inside `execute`, before `publish` clears the volume.
    assert steps("execute").index(check) < steps("execute").index(
        next(step for step in steps("execute") if step.get("id") == "docs")
    )


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_check_diagnostics_prints_failing_and_stale_tests(tmp_path):
    report = json.dumps(
        {
            "unlisted_failures": ["tests/test_a.py::test_x", "tests/test_b.py::test_y"],
            "stale_entries": ["tests/test_old.py::test_z"],
            "results": {"tests/test_a.py::test_x": "fail"},
        }
    )
    out = run_diagnostics(tmp_path, "check-diagnostics", {"report.json": report})
    assert "tests/test_a.py::test_x" in out
    assert "tests/test_b.py::test_y" in out
    assert "tests/test_old.py::test_z" in out


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_check_diagnostics_never_fails_on_a_missing_or_unusable_report(tmp_path):
    assert "missing or unusable" in run_diagnostics(tmp_path, "check-diagnostics", {})
    assert "missing or unusable" in run_diagnostics(
        tmp_path, "check-diagnostics", {"report.json": "{not json"}
    )


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_check_diagnostics_sanitizes_and_caps_the_list(tmp_path):
    names = [f"tests/test_{i}.py::test_{i}" for i in range(25)]
    names[0] = "tests/test_0.py::test_0\ninjected line\r\x1b[31m"
    report = json.dumps(
        {"unlisted_failures": names, "stale_entries": [], "results": {}}
    )
    out = run_diagnostics(tmp_path, "check-diagnostics", {"report.json": report})
    assert "injected line" in out
    assert "\x1b" not in out
    assert "  tests/test_0.py::test_0 injected line" in out
    assert "... and 5 more" in out
    assert "tests/test_24.py::test_24" not in out
    assert all(len(line) <= 122 for line in out.splitlines())


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_docs_diagnostics_prints_only_error_rule_file_and_line(tmp_path):
    docs = json.dumps(
        {
            "alerts": [
                {
                    "path": "docs/a.md",
                    "line": 12,
                    "check": "plain-english.Acronyms",
                    "severity": "error",
                    "message": "DO-NOT-PRINT-FREE-TEXT",
                },
                {
                    "path": "docs/b.md",
                    "line": 3,
                    "check": "other.Rule",
                    "severity": "warning",
                    "message": "DO-NOT-PRINT-FREE-TEXT",
                },
            ]
        }
    )
    out = run_diagnostics(tmp_path, "docs-diagnostics", {"docs.json": docs})
    assert "docs/a.md:12: plain-english.Acronyms" in out
    assert "docs/b.md" not in out
    assert "DO-NOT-PRINT-FREE-TEXT" not in out


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_docs_diagnostics_never_fails_on_a_missing_or_unusable_report(tmp_path):
    assert "missing or unusable" in run_diagnostics(tmp_path, "docs-diagnostics", {})
    assert "no error-level alerts" in run_diagnostics(
        tmp_path,
        "docs-diagnostics",
        {"docs.json": json.dumps({"alerts": [{"severity": "warning"}]})},
    )


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_docs_diagnostics_treats_non_list_alerts_as_unusable(tmp_path):
    for alerts in (None, 42, "error"):
        out = run_diagnostics(
            tmp_path, "docs-diagnostics", {"docs.json": json.dumps({"alerts": alerts})}
        )
        assert "missing or unusable" in out


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_docs_diagnostics_handles_unencodable_characters(tmp_path):
    docs = json.dumps(
        {
            "alerts": [
                {
                    "path": "docs/\ud800.md",
                    "line": 4,
                    "check": "plain-english.Acronyms",
                    "severity": "error",
                    "message": "free text must not print",
                }
            ]
        }
    )
    out = run_diagnostics(tmp_path, "docs-diagnostics", {"docs.json": docs})
    assert "docs/" in out
    assert "plain-english.Acronyms" in out
    assert "free text must not print" not in out


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_check_diagnostics_handles_unencodable_characters(tmp_path):
    report = json.dumps({"unlisted_failures": ["tests/test_\ud800.py::test_x"]})
    out = run_diagnostics(tmp_path, "check-diagnostics", {"report.json": report})
    assert "tests/" in out
    assert "test_x" in out


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_check_diagnostics_cap_is_per_section(tmp_path):
    report = json.dumps(
        {
            "unlisted_failures": [
                f"tests/unlisted_{i}.py::test_{i}" for i in range(25)
            ],
            "stale_entries": [f"tests/stale_{i}.py::test_{i}" for i in range(25)],
        }
    )
    out = run_diagnostics(tmp_path, "check-diagnostics", {"report.json": report})
    assert out.count("... and 5 more") == 2
    assert "tests/unlisted_19.py::test_19" in out
    assert "tests/stale_19.py::test_19" in out
    assert "tests/unlisted_24.py::test_24" not in out
    assert "tests/stale_24.py::test_24" not in out
