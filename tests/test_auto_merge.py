"""Check which pull requests the metadata-only workflow asks GitHub to merge."""

import json
import subprocess
from pathlib import Path

import jsonschema
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/owner-review-handoff.yml"
SCHEMA = ROOT / "qualification/quality/metadata_workflow.schema.json"
BASE = "henss/campo"
FORK = "contributor/campo"
HEAD = "a" * 40
BRANCH = "synthetic-topic"


def workflow():
    return yaml.safe_load(WORKFLOW.read_text())


def test_schema_rejects_unreviewed_commands_in_merge_job():
    document = workflow()
    step = document["jobs"]["arm-auto-merge"]["steps"][0]
    jsonschema.validate(document, json.loads(SCHEMA.read_text()))
    step["run"] += "echo unexpected-command\n"

    with pytest.raises(jsonschema.ValidationError, match="was expected"):
        jsonschema.validate(document, json.loads(SCHEMA.read_text()))


@pytest.mark.parametrize(
    ("event", "source"),
    [("pull_request", FORK), ("pull_request_review", BASE)],
)
def test_auto_merge_requests_only_the_current_ready_pr(
    tmp_path, monkeypatch, event, source
):
    head = {"sha": HEAD, "ref": BRANCH, "repo": {"full_name": FORK}}
    eligible = {"draft": False, "auto_merge": None, "head": head}
    pulls = [
        eligible | {"number": 41},
        eligible | {"number": 42, "draft": True},
        eligible | {"number": 43, "auto_merge": {}},
        eligible | {"number": 44, "head": head | {"sha": "b" * 40}},
        eligible | {"number": 45, "head": head | {"repo": None}},
        eligible | {"number": 46, "head": head | {"ref": "other-topic"}},
    ]
    (tmp_path / "pulls.json").write_text(json.dumps(pulls))
    (tmp_path / "event.json").write_text(
        json.dumps(
            {
                "workflow_run": {
                    "head_sha": HEAD,
                    "head_branch": BRANCH,
                    "head_repository": {"full_name": source},
                    "event": event,
                }
            }
        )
    )
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'case "$1 $2" in\n'
        '  "api --paginate") cat pulls.json ;;\n'
        '  "pr merge") printf "%s\\n" "$*" >> calls.txt ;;\n'
        "  *) exit 2 ;;\n"
        "esac\n"
    )
    gh.chmod(0o755)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(tmp_path / "event.json"))
    monkeypatch.setenv("GITHUB_REPOSITORY", BASE)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")

    step = workflow()["jobs"]["arm-auto-merge"]["steps"][0]
    subprocess.run(  # noqa: S603 -- runs the tracked script against a local CLI stub
        ["/bin/bash", "-c", step["run"]], cwd=tmp_path, check=True, timeout=10
    )

    assert (tmp_path / "calls.txt").read_text().splitlines() == [
        f"pr merge 41 --repo {BASE} --merge --auto --match-head-commit {HEAD}"
    ]


def test_owner_review_handoff_grants_issues_write_for_auto_close():
    document = workflow()
    jsonschema.validate(document, json.loads(SCHEMA.read_text()))
    assert document["jobs"]["arm-auto-merge"]["permissions"]["issues"] == "write"


def test_close_linked_issues_workflow_stays_metadata_only():
    wf_path = ROOT / ".github/workflows/close-linked-issues.yml"
    raw = wf_path.read_text(encoding="utf-8")
    document = yaml.safe_load(raw)
    assert document["permissions"] == {}
    job = document["jobs"]["close-merged-links"]
    assert job["permissions"] == {"issues": "write", "pull-requests": "read"}
    assert "contents: write" not in raw
    step = job["steps"][0]
    assert step["uses"] == (
        "actions/github-script@3a2844b7e9c422d3c10d287c895573f7108da1b3"
    )
    assert "closedByPullRequestsReferences" in step["with"]["script"]
