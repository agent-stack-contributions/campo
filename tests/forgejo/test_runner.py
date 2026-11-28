"""Real published Runner jobs, red/green execution and native execution approval.

Independent review is synthetic in this CI fixture. No model prompt or result goes
to hosted CI. The production private head-review connection is admitted separately.
"""

import base64
import json
import os
import secrets
import time

import pytest

from .native import ROOT
from .runner import capture_actions, native_runners
from .test_delivery import ROUTE, approve, change, held
from .tokens import scope_delivery_tokens


def wait_run(forge, head):
    deadline = time.monotonic() + 210
    while time.monotonic() < deadline:
        status, body = forge.api("owner", "GET", ROUTE + "/actions/runs?limit=50")
        assert status == 200
        for run in body["workflow_runs"]:
            event = run["event_payload"]
            event = json.loads(event) if isinstance(event, str) else event
            if event.get("pull_request", {}).get("head", {}).get("sha") != head:
                continue
            if run["status"] in {
                "success",
                "failure",
                "cancelled",
                "skipped",
            } or (run["status"] == "blocked" and run["need_approval"]):
                forge.events.append(
                    {
                        "case": "native-actions-run",
                        "head": head,
                        "run_id": run["id"],
                        "status": run["status"],
                        "trigger_event": run["trigger_event"],
                        "need_approval": run["need_approval"],
                        "url": run["html_url"],
                    }
                )
                return run
        time.sleep(1)
    raise AssertionError(
        "Native Actions run did not settle within the fixture deadline"
    )


@pytest.mark.parametrize("forge", [{"actions": True}], indirect=True)
def test_native_runner_checks_actual_candidate_and_supplies_execution_approval(forge):
    if os.environ.get("RUN_NATIVE_RUNNER_INTEGRATION") != "1":
        pytest.skip("requires pinned native Runner; enabled in native-installation CI")
    assert "FORGEJO_RUNNER_BINARY" in os.environ
    workflow = (ROOT / "qualification/ci/native-delivery.fixture.yaml").read_bytes()
    assert forge.api("owner", "PATCH", ROUTE, {"has_actions": True})[0] == 200
    assert (
        forge.api(
            "owner",
            "POST",
            ROUTE + "/contents/.forgejo/workflows/native.yaml",
            {
                "branch": "main",
                "message": "Admit synthetic native target workflow",
                "content": base64.b64encode(workflow).decode(),
            },
        )[0]
        == 201
    )
    policy = {"protected_paths": [".forgejo/**"]}
    forge.policy(policy)
    assert forge.api("author", "POST", ROUTE + "/forks", {"name": "proposal"})[0] == 202
    scope_delivery_tokens(forge)
    for name, value in {
        "READ_TOKEN": forge.tokens["verifier"],
        "VERIFIER_TOKEN": forge.tokens["verifier"],
        "MERGER_TOKEN": forge.tokens["merger"],
        "CANARY": secrets.token_hex(24),
    }.items():
        assert forge.api(
            "owner", "PUT", ROUTE + "/actions/secrets/" + name, {"data": value}
        )[0] in {201, 204}
    with native_runners(forge):
        _exercise_native_run(forge, policy)


def _exercise_native_run(forge, policy):
    bad = change(forge, "VALUE = 0\n")
    status, pull = forge.api(
        "author",
        "POST",
        ROUTE + "/pulls",
        {
            "title": "Real native CI synthetic qualification",
            "head": "fixture-author:main",
            "base": "main",
        },
    )
    assert status == 201
    number = pull["number"]
    assert wait_run(forge, bad)["status"] == "failure"
    red_log = capture_actions(forge)
    assert "ISOLATION_PASSED" in red_log
    assert "candidate-value-regression" in red_log
    _, statuses = forge.api("owner", "GET", ROUTE + "/statuses/" + bad)
    contexts = sorted({s["context"] for s in statuses})
    assert len(contexts) == 5, contexts
    forge.policy(dict(policy, status_checks=contexts))
    approve(forge, "reviewer", number, bad)
    held(forge, "native-ci-red-blocks-merge", number, bad)
    good = change(forge, "VALUE = 42\n")
    assert wait_run(forge, good)["status"] == "success"
    _, reviews = forge.api("owner", "GET", ROUTE + f"/pulls/{number}/reviews")
    executed = [
        r
        for r in reviews
        if r["user"]["login"] == "fixture-verifier"
        and r["commit_id"] == good
        and r["state"] == "APPROVED"
    ]
    assert len(executed) == 1
    held(forge, "native-ci-green-still-needs-current-review", number, good)
    approve(forge, "reviewer", number, good)
    for _ in range(60):
        _, pull = forge.api("owner", "GET", ROUTE + f"/pulls/{number}")
        if pull["merged"]:
            break
        time.sleep(1)
    assert pull["merged"]
    _, main = forge.api("owner", "GET", ROUTE + "/branches/main")
    assert main["commit"]["id"] == good
    forge.events.append(
        {
            "case": "native-runner-delivered",
            "head": good,
            "main": main["commit"]["id"],
            "required_native_contexts": contexts,
            "execution_approval_from_real_ci": executed[0],
            "independent_review": "synthetic fixture only",
        }
    )
    offline_log = capture_actions(forge)
    assert "candidate-value-regression" in offline_log
    assert "ISOLATION_PASSED" in offline_log
    assert "Native auto-merge queued by dedicated delivery job" in offline_log
