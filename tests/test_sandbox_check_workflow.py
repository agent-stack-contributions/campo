"""The offline check workflow: Campo lanes only, no remote actions, fixture contract."""

import shutil
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from control_plane.sandbox import actions

WORKFLOW = Path(".forgejo/workflows/check.yml")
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
    for job in ("source", "execute", "publish"):
        assert jobs()[job]["if"] == guard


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


def test_the_workflow_keeps_least_privilege_and_serialises_runs():
    assert document()["permissions"] == {"contents": "read"}
    assert document()["concurrency"]["group"] == "campo-check"
    assert document()["concurrency"]["cancel-in-progress"] is False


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
