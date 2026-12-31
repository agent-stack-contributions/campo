"""Check which pull requests and linked issues metadata-only workflows touch."""

import json
import subprocess
from pathlib import Path

import jsonschema
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/owner-review-handoff.yml"
CLOSE_ISSUES_WORKFLOW = ROOT / ".github/workflows/close-linked-issues.yml"
SCHEMA = ROOT / "qualification/quality/metadata_workflow.schema.json"
BASE = "henss/campo"
FORK = "contributor/campo"
HEAD = "a" * 40
BRANCH = "synthetic-topic"


def workflow():
    return yaml.safe_load(WORKFLOW.read_text())


def close_issues_workflow():
    return yaml.safe_load(CLOSE_ISSUES_WORKFLOW.read_text(encoding="utf-8"))


def _pr(number, state="MERGED", merged_at="2026-12-29T10:00:00Z", **overrides):
    data = {
        "number": number,
        "state": state,
        "mergedAt": merged_at if state == "MERGED" else None,
        "lastEditedAt": None,
        "baseRefName": "main",
        "repository": {"nameWithOwner": BASE},
    }
    data.update(overrides)
    return data


def _issue(
    number,
    prs,
    reopened_at=None,
    pr_page_info=None,
    created_at="2026-12-29T00:00:00Z",
):
    reopened = [{"createdAt": reopened_at}] if reopened_at else []
    page_info = pr_page_info or {"hasNextPage": False, "endCursor": None}
    return {
        "number": number,
        "createdAt": created_at,
        "timelineItems": {"nodes": reopened},
        "closedByPullRequestsReferences": {"pageInfo": page_info, "nodes": prs},
    }


def _run_close_sweep(tmp_path, monkeypatch, issue_pages, extra_pr_pages=None):
    fixture = {
        "defaultBranch": "main",
        "issuePages": issue_pages,
        "extraPrPages": extra_pr_pages or {},
    }
    (tmp_path / "graphql_data.json").write_text(json.dumps(fixture), encoding="utf-8")
    calls_path = tmp_path / "rest_calls.jsonl"
    fake_gh = tmp_path / "gh"
    fake_gh.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        'data = json.loads(Path("graphql_data.json").read_text())\n'
        "def kv(flag):\n"
        "    out = {}\n"
        "    i = 0\n"
        "    while i < len(args):\n"
        "        if args[i] == flag and i + 1 < len(args):\n"
        '            k, v = args[i + 1].split("=", 1)\n'
        "            out[k] = v\n"
        "            i += 2\n"
        "        else:\n"
        "            i += 1\n"
        "    return out\n"
        'if args[:2] == ["api", "graphql"]:\n'
        '    f_vars = kv("-f")\n'
        '    F_vars = kv("-F")\n'
        '    if "issue(number:" in f_vars.get("query", ""):\n'
        '        key = f"{F_vars[\x27number\x27]}:{f_vars.get(\x27prCursor\x27, \x27\x27)}"\n'
        '        page = data["extraPrPages"][key]\n'
        '        out = {"data": {"repository": {"issue": {"closedByPullRequestsReferences": page}}}}\n'
        "    else:\n"
        '        cursor = f_vars.get("cursor", "")\n'
        '        page = data["issuePages"][cursor]\n'
        '        out = {"data": {"repository": {"defaultBranchRef": {"name": data["defaultBranch"]}, "issues": page}}}\n'
        "    print(json.dumps(out))\n"
        "    sys.exit(0)\n"
        'with Path("rest_calls.jsonl").open("a", encoding="utf-8") as fh:\n'
        '    fh.write(json.dumps(args) + "\\n")\n',
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    monkeypatch.setenv("GITHUB_REPOSITORY", BASE)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    step = close_issues_workflow()["jobs"]["close-merged-links"]["steps"][0]
    subprocess.run(  # noqa: S603 -- runs the tracked script against a local CLI stub
        ["/bin/bash", "-c", step["run"]], cwd=tmp_path, check=True, timeout=15
    )
    if not calls_path.exists():
        return []
    return [json.loads(line) for line in calls_path.read_text().splitlines()]


def test_schema_rejects_unreviewed_commands_in_merge_job():
    document = workflow()
    step = document["jobs"]["arm-auto-merge"]["steps"][0]
    jsonschema.validate(document, json.loads(SCHEMA.read_text()))
    step["run"] += "echo unexpected-command\n"

    with pytest.raises(jsonschema.ValidationError, match="was expected"):
        jsonschema.validate(document, json.loads(SCHEMA.read_text()))


@pytest.mark.parametrize(
    ("event", "source", "head_repo"),
    [
        ("pull_request", BASE, BASE),
        ("pull_request_review", BASE, BASE),
        ("pull_request", FORK, FORK),
        ("pull_request_review", BASE, FORK),
    ],
)
def test_auto_merge_requests_only_the_current_ready_pr(
    tmp_path, monkeypatch, event, source, head_repo
):
    head = {"sha": HEAD, "ref": BRANCH, "repo": {"full_name": head_repo}}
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

    calls = tmp_path / "calls.txt"
    requested = calls.read_text().splitlines() if calls.exists() else []
    expected = f"pr merge 41 --repo {BASE} --merge --auto --match-head-commit {HEAD}"
    assert requested == ([expected] if head_repo == BASE else [])


def test_close_linked_issues_workflow_stays_metadata_only():
    raw = CLOSE_ISSUES_WORKFLOW.read_text(encoding="utf-8")
    document = yaml.safe_load(raw)
    assert document["permissions"] == {}
    job = document["jobs"]["close-merged-links"]
    assert job["permissions"] == {"issues": "write", "pull-requests": "read"}
    assert "actions/checkout" not in raw
    assert "contents: write" not in raw
    assert len(job["steps"]) == 1
    step = job["steps"][0]
    assert step["env"] == {"GH_TOKEN": "${{ github.token }}"}
    assert "closedByPullRequestsReferences" in step["run"]
    assert "REOPENED_EVENT" in step["run"]
    assert "lastEditedAt" in step["run"]
    assert "createdAt" in step["run"]


def test_close_linked_issues_filters_repo_branch_and_state(tmp_path, monkeypatch):
    issue_pages = {
        "": {
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [
                _issue(1, [_pr(10)]),
                _issue(2, [_pr(11, state="CLOSED")]),
                _issue(3, [_pr(12, baseRefName="release/v1")]),
                _issue(4, [_pr(13, repository={"nameWithOwner": FORK})]),
            ],
        }
    }
    calls = _run_close_sweep(tmp_path, monkeypatch, issue_pages)
    assert calls == [
        [
            "api",
            "-X",
            "POST",
            f"repos/{BASE}/issues/1/comments",
            "-f",
            "body=Closed by #10.",
        ],
        [
            "api",
            "-X",
            "PATCH",
            f"repos/{BASE}/issues/1",
            "-f",
            "state=closed",
            "-f",
            "state_reason=completed",
        ],
    ]


def test_close_linked_issues_paginates_issues_and_linked_prs(tmp_path, monkeypatch):
    issue_pages = {
        "": {
            "pageInfo": {"hasNextPage": True, "endCursor": "issue-p2"},
            "nodes": [
                _issue(
                    20,
                    [_pr(200)],
                    pr_page_info={"hasNextPage": True, "endCursor": "pr-20-p2"},
                )
            ],
        },
        "issue-p2": {
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [
                _issue(
                    21,
                    [_pr(201, state="CLOSED")],
                    pr_page_info={"hasNextPage": True, "endCursor": "pr-21-p2"},
                )
            ],
        },
    }
    extra_pr_pages = {
        "20:pr-20-p2": {
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [_pr(202, state="OPEN")],
        },
        "21:pr-21-p2": {
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [_pr(203)],
        },
    }
    calls = _run_close_sweep(tmp_path, monkeypatch, issue_pages, extra_pr_pages)
    assert calls == [
        [
            "api",
            "-X",
            "POST",
            f"repos/{BASE}/issues/21/comments",
            "-f",
            "body=Closed by #203.",
        ],
        [
            "api",
            "-X",
            "PATCH",
            f"repos/{BASE}/issues/21",
            "-f",
            "state=closed",
            "-f",
            "state_reason=completed",
        ],
    ]


def test_close_linked_issues_respects_reopened_events(tmp_path, monkeypatch):
    issue_pages = {
        "": {
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [
                _issue(
                    30,
                    [_pr(300, merged_at="2026-12-29T10:00:00Z")],
                    reopened_at="2026-12-29T10:00:00Z",
                ),
                _issue(
                    31,
                    [_pr(301, merged_at="2026-12-29T08:00:00Z")],
                    reopened_at="2026-12-29T12:00:00Z",
                ),
                _issue(
                    32,
                    [
                        _pr(302, merged_at="2026-12-29T08:00:00Z"),
                        _pr(303, merged_at="2026-12-29T14:00:00Z"),
                    ],
                    reopened_at="2026-12-29T12:00:00Z",
                ),
            ],
        }
    }
    calls = _run_close_sweep(tmp_path, monkeypatch, issue_pages)
    assert calls == [
        [
            "api",
            "-X",
            "POST",
            f"repos/{BASE}/issues/32/comments",
            "-f",
            "body=Closed by #303.",
        ],
        [
            "api",
            "-X",
            "PATCH",
            f"repos/{BASE}/issues/32",
            "-f",
            "state=closed",
            "-f",
            "state_reason=completed",
        ],
    ]


def test_close_linked_issues_applies_multi_pr_semantics(tmp_path, monkeypatch):
    issue_pages = {
        "": {
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [
                _issue(40, [_pr(400), _pr(401, state="OPEN")]),
                _issue(41, [_pr(12), _pr(10), _pr(12)]),
                _issue(42, [_pr(402), _pr(403, state="CLOSED")]),
            ],
        }
    }
    calls = _run_close_sweep(tmp_path, monkeypatch, issue_pages)
    assert calls == [
        [
            "api",
            "-X",
            "POST",
            f"repos/{BASE}/issues/41/comments",
            "-f",
            "body=Closed by #10, #12.",
        ],
        [
            "api",
            "-X",
            "PATCH",
            f"repos/{BASE}/issues/41",
            "-f",
            "state=closed",
            "-f",
            "state_reason=completed",
        ],
        [
            "api",
            "-X",
            "POST",
            f"repos/{BASE}/issues/42/comments",
            "-f",
            "body=Closed by #402.",
        ],
        [
            "api",
            "-X",
            "PATCH",
            f"repos/{BASE}/issues/42",
            "-f",
            "state=closed",
            "-f",
            "state_reason=completed",
        ],
    ]


def test_close_linked_issues_rejects_post_merge_edits_and_pre_creation_merges(
    tmp_path, monkeypatch
):
    issue_pages = {
        "": {
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [
                _issue(
                    50,
                    [_pr(500, merged_at="2026-12-28T23:59:59Z")],
                    created_at="2026-12-29T00:00:00Z",
                ),
                _issue(
                    51,
                    [
                        _pr(
                            501,
                            merged_at="2026-12-29T10:00:00Z",
                            lastEditedAt="2026-12-29T10:00:01Z",
                        )
                    ],
                ),
                _issue(
                    52,
                    [
                        _pr(
                            502,
                            merged_at="2026-12-29T10:00:00Z",
                            lastEditedAt="2026-12-29T09:59:59Z",
                        )
                    ],
                ),
            ],
        }
    }
    calls = _run_close_sweep(tmp_path, monkeypatch, issue_pages)
    assert calls == [
        [
            "api",
            "-X",
            "POST",
            f"repos/{BASE}/issues/52/comments",
            "-f",
            "body=Closed by #502.",
        ],
        [
            "api",
            "-X",
            "PATCH",
            f"repos/{BASE}/issues/52",
            "-f",
            "state=closed",
            "-f",
            "state_reason=completed",
        ],
    ]


def test_close_linked_issues_scopes_open_pr_check_and_skips_null_nodes(
    tmp_path, monkeypatch
):
    issue_pages = {
        "": {
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [
                None,
                _issue(
                    60,
                    [
                        None,
                        _pr(600),
                        _pr(601, state="OPEN", repository={"nameWithOwner": FORK}),
                        _pr(602, state="OPEN", baseRefName="release/v1"),
                    ],
                ),
                _issue(61, [_pr(603), _pr(604, state="OPEN")]),
            ],
        }
    }
    calls = _run_close_sweep(tmp_path, monkeypatch, issue_pages)
    assert calls == [
        [
            "api",
            "-X",
            "POST",
            f"repos/{BASE}/issues/60/comments",
            "-f",
            "body=Closed by #600.",
        ],
        [
            "api",
            "-X",
            "PATCH",
            f"repos/{BASE}/issues/60",
            "-f",
            "state=closed",
            "-f",
            "state_reason=completed",
        ],
    ]
