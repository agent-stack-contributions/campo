"""`campo-merge` (CAM-79): the merge predicate, the account and its reversibility."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from control_plane.clients.forgejo import ForgejoClient
from control_plane.delivery import merge
from control_plane.sandbox import delivery, merger

ROOT = Path(__file__).resolve().parents[1]
HEAD = "b" * 40
OLD = "a" * 40
SLUG = "campo-team/campo"
AGENT = "11111111-2222-4333-8444-555555555555"
OTHER = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
LEAD = "99999999-8888-4777-8666-555555555555"
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def pull(**change):
    base = {
        "number": 7,
        "draft": False,
        "mergeable": True,
        "user": {"login": f"pc-{AGENT}"},
        "base": {"ref": "main"},
        "head": {"sha": HEAD, "repo": {"full_name": SLUG}},
        "requested_reviewers": [],
        "requested_reviewers_teams": [],
    }
    return {**base, **change}


def approval(login=f"pc-{OTHER}", state="APPROVED", commit=HEAD, **extra):
    return {
        "state": state,
        "commit_id": commit,
        "user": {"login": login},
        "stale": False,
        "dismissed": False,
        **extra,
    }


GREEN = [{"id": 1, "context": "campo/check", "status": "success"}]
SAFE = [{"filename": "control_plane/x.py"}]


def decide(
    pr=None, reviews=None, statuses=GREEN, files=SAFE, owner_globs=None, **options
):
    facts = merge.Facts(
        pr or pull(),
        [approval()] if reviews is None else reviews,
        statuses,
        files,
        merge.OWNER_GATED if owner_globs is None else owner_globs,
    )
    return merge.eligible(
        facts,
        **{"repository": SLUG, "enabled": True, **options},
    )


def test_an_approved_green_ordinary_change_may_land():
    assert decide().ok


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("flag off", {"enabled": False}),
        ("draft", {"pr": pull(draft=True)}),
        ("wrong base", {"pr": pull(base={"ref": "dev"})}),
        ("fork", {"pr": pull(head={"sha": HEAD, "repo": {"full_name": "x/y"}})}),
        ("not mergeable", {"pr": pull(mergeable=False)}),
        ("authored by merger", {"pr": pull(user={"login": "campo-merge"})}),
        (
            "owner sync",
            {
                "pr": pull(
                    user={"login": "owner"},
                    head={
                        "sha": HEAD,
                        "ref": f"campo-sync/{HEAD}",
                        "repo": {"full_name": SLUG},
                    },
                )
            },
        ),
        ("no review", {"reviews": []}),
        ("stale approval", {"reviews": [approval(commit="a" * 40)]}),
        ("flagged stale", {"reviews": [approval(stale=True)]}),
        ("dismissed", {"reviews": [approval(dismissed=True)]}),
        ("self approval", {"reviews": [approval(login=f"pc-{AGENT}")]}),
        ("merger approval", {"reviews": [approval(login="campo-merge")]}),
        ("comment only", {"reviews": [approval(state="COMMENT")]}),
        (
            "changes requested",
            {"reviews": [approval(), approval("rev", "REQUEST_CHANGES")]},
        ),
        ("official request open", {"pr": pull(requested_reviewers=[{"login": "o"}])}),
        (
            "check red",
            {"statuses": [{"id": 1, "context": "campo/check", "status": "failure"}]},
        ),
        ("check missing", {"statuses": []}),
        (
            "other context green",
            {"statuses": [{"id": 1, "context": "x", "status": "success"}]},
        ),
    ],
)
def test_each_rule_holds_a_head_back(name, arguments):
    assert not decide(**arguments).ok, name


def test_the_sync_prefix_matches_the_branch_repo_sync_opens():
    source = (ROOT / "control_plane/sandbox/forge.py").read_text()
    assert f'branch = f"{merge.SYNC_PREFIX}{{head}}"' in source


def test_an_ordinary_branch_named_like_sync_elsewhere_still_lands():
    branch = {"sha": HEAD, "ref": "feature/campo-sync/x", "repo": {"full_name": SLUG}}
    assert decide(pr=pull(head=branch)).ok


def test_the_author_is_the_same_agent_under_another_login():
    other_login = f"pc-{AGENT.upper()}"
    assert not decide(reviews=[approval(login=other_login)]).ok


def test_a_later_status_replaces_an_earlier_one():
    rows = [
        {"id": 1, "context": "campo/check", "status": "success"},
        {"id": 2, "context": "campo/check", "status": "failure"},
    ]
    assert not decide(statuses=rows).ok


@pytest.mark.parametrize(
    "path",
    [
        ".forgejo/workflows/check.yml",
        ".forgejo/CODEOWNERS",
        "config/catalog/check-image.yml",
        "qualification/quality/x.py",
        "mise.toml",
        "pyproject.toml",
        "deploy/roles/a/tasks/main.yml",
    ],
)
def test_every_owner_gated_path_blocks_the_merge(path):
    assert merge.gated(path)
    assert not decide(files=[{"filename": path}]).ok


def test_a_project_can_gate_its_own_lock_file():
    """`delivery.owner_gated` widens the list, so a project gates its own lock."""
    globs = (".forgejo/**", "requirements.lock")
    assert merge.touched([{"filename": "requirements.lock"}], globs)
    assert not decide(files=[{"filename": "requirements.lock"}], owner_globs=globs).ok
    assert decide(files=[{"filename": "requirements.lock"}]).ok


def test_the_globs_file_is_read_with_the_workflow_always_gated(tmp_path):
    path = tmp_path / "owner-gated.json"
    path.write_text('["requirements.lock"]')
    assert merge.owner_gated_from(str(path)) == (".forgejo/**", "requirements.lock")
    path.write_text('["requirements.lock", ".forgejo/**"]')
    assert set(merge.owner_gated_from(str(path))) == {
        ".forgejo/**",
        "requirements.lock",
    }
    path.write_text('{"globs": []}')
    with pytest.raises(ValueError, match="JSON list"):
        merge.owner_gated_from(str(path))


def test_the_old_path_of_a_rename_is_gated_too():
    rename = {"filename": "docs/mise.txt", "previous_filename": "mise.toml"}
    assert not decide(files=[rename]).ok
    assert merge.touched([rename]) == ["mise.toml"]


@pytest.mark.parametrize(
    "path", ["docs/mise.toml.md", "control_plane/catalog.py", "x/mise.toml"]
)
def test_look_alike_paths_are_not_gated(path):
    assert not merge.gated(path)


def test_every_adr_glob_is_in_the_forgejo_codeowners():
    text = (ROOT / ".forgejo/CODEOWNERS").read_text()
    rules = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    patterns = [line.split()[0] for line in rules]
    # Forgejo 15 matches CODEOWNERS patterns as regexes against repo-relative paths
    # (no leading `/`), directly matching `merge.glob_regex`.
    assert patterns == [merge.glob_regex(glob) for glob in merge.OWNER_GATED]
    assert all(line.endswith("@owner") for line in rules)


def test_codeowners_patterns_match_what_gated_says():
    text = (ROOT / ".forgejo/CODEOWNERS").read_text()
    regexes = [
        re.compile(line.split()[0])
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    probes = [
        ".forgejo/CODEOWNERS",
        "config/catalog/a.yml",
        "mise.toml",
        "pyproject.toml",
        "deploy/x",
        "docs/mise.toml",
        "control_plane/a.py",
        "README.md",
    ]
    for path in probes:
        assert any(r.match(path) for r in regexes) == merge.gated(path), path


class Forge(ForgejoClient):
    """A fake `campo-merge` view of Forgejo: reads are canned, merges are recorded."""

    def __init__(  # noqa: PLR0913 -- a plain fixture of canned facts
        self, pulls, reviews, statuses, files, main=HEAD, merge_status=200
    ):  # pylint: disable=super-init-not-called
        self._canned = (pulls, reviews, files, statuses)
        self.main, self.merge_status = main, merge_status
        self.merged = []
        self.deleted = []
        self.main_statuses = []
        self.merge_error = None

    def call(self, path, body=None, method=None):
        if path.endswith("/branches/main"):
            return {"commit": {"id": self.main, "timestamp": NOW.isoformat()}}
        return next(
            p for p in self._canned[0] if path.endswith(f"/pulls/{p['number']}")
        )

    def request(self, method, path, body=None):
        from types import SimpleNamespace

        if method == "DELETE":
            self.deleted.append((path, body))
            return SimpleNamespace(status=204, data=None, headers={})
        if method == "POST":
            if self.merge_error is not None:
                raise self.merge_error
            self.merged.append((path, body))
            return SimpleNamespace(status=self.merge_status, data=None, headers={})
        data = self.listing(path)
        return SimpleNamespace(
            status=200, data=data, headers={"x-total-count": str(len(data))}
        )

    def listing(self, path):
        pulls, reviews, files, statuses = self._canned
        path = path.split("?")[0]
        if path.endswith("/pulls"):
            return pulls
        if path.endswith("/reviews"):
            return reviews
        if path.endswith("/files"):
            return files
        if self.main in path:
            return self.main_statuses
        return statuses


class Board:
    """A fake Paperclip: issues by idempotency key.

    Mimics the review stage: a `done` PATCH on an issue whose stage is pending
    returns it as `in_review` unless that PATCH clears executionPolicy. Lists
    and reads drop idempotencyKey, as the live server does.
    """

    def __init__(self):
        self.issues = {}
        self.comments = {}

    @staticmethod
    def view(issue):
        return {key: value for key, value in issue.items() if key != "idempotencyKey"}

    def __call__(self, path, body=None, method=None):
        if path.endswith("/agents"):
            return []
        if path.endswith("/comments"):
            rows = self.comments.setdefault(path, [])
            if body is not None:
                rows.append(body)
            return rows
        if path.endswith("/issues") and body is not None:
            key = body["idempotencyKey"]
            self.issues.setdefault(key, {"id": key, "status": "todo", **body})
            return self.view(self.issues[key])
        if "?" in path:
            return [
                {**self.view(issue), "executionPolicy": None}
                for issue in self.issues.values()
            ]
        issue = next(i for i in self.issues.values() if path.endswith(i["id"]))
        stage = issue.get("executionPolicy") or {}
        clears = "executionPolicy" in body and body["executionPolicy"] is None
        was_in_review = issue.get("status") == "in_review"
        issue.update(body)
        if body.get("status") == "done":
            if stage.get("stages") and not clears:
                issue["status"] = "in_review"
                issue["executionState"] = {"status": "pending"}
            elif clears and was_in_review and issue.get("returnAssignee"):
                # Paperclip's `!policy` branch parks this combination in progress.
                issue["status"] = "in_progress"
                issue["executionState"] = None
            else:
                issue["status"] = "done"
                issue["executionState"] = None
        return self.view(issue)


CONF = merge.Conf(SLUG, "co", "proj", LEAD)


def test_a_merge_names_the_evaluated_head_so_a_moved_head_is_refused():
    forge = Forge([pull()], [approval()], GREEN, SAFE)
    forge.main_statuses = GREEN
    result = merge.run(forge, Board(), CONF, NOW)
    assert result == {f"PR-7@{HEAD}": f"merged at {HEAD}"}
    assert forge.merged == [
        (f"/repos/{SLUG}/pulls/7/merge", {"Do": "merge", "head_commit_id": HEAD})
    ]


def test_a_merge_closes_a_reviewed_tracker_and_its_open_review_tasks():
    """A pending review stage must not leave a merged pull request's tasks open."""
    forge = Forge([pull()], [approval()], GREEN, SAFE)
    forge.main_statuses = GREEN
    board = Board()
    stage = {
        "stages": [
            {
                "type": "review",
                "participants": [{"type": "agent", "agentId": OTHER}],
            }
        ]
    }
    board.issues["tracker"] = {
        "id": "tracker-7",
        "projectId": "proj",
        "title": "Delivery PR #7: t",
        "description": "Delivery tracker for pull request #7 of `campo-team/campo`. One task per head.",
        "status": "in_progress",
        "executionPolicy": stage,
        "executionState": {"status": "pending"},
        "returnAssignee": LEAD,
    }
    board.issues[f"PR-7@{HEAD}"] = {
        "id": "review-7",
        "projectId": "proj",
        "parentId": "tracker-7",
        "title": f"Review PR #7 at {HEAD[:12]}",
        "description": "Review task.",
        "status": "in_review",
        "executionPolicy": stage,
        "executionState": {"status": "pending"},
        "returnAssignee": LEAD,
    }
    board.issues["PR-7@old"] = {
        "id": "review-old",
        "projectId": "proj",
        "parentId": "tracker-7",
        "title": f"Review PR #7 at {OLD[:12]}",
        "description": "Superseded review task.",
        "status": "done",
    }
    result = merge.run(forge, board, CONF, NOW)
    assert result == {f"PR-7@{HEAD}": f"merged at {HEAD}"}
    assert board.issues["tracker"]["status"] == "done"
    assert board.issues["tracker"]["executionPolicy"] is None
    assert board.issues[f"PR-7@{HEAD}"]["status"] == "done"
    assert board.issues[f"PR-7@{HEAD}"]["executionPolicy"] is None
    assert board.issues["PR-7@old"]["status"] == "done"


def test_a_held_pull_request_is_not_merged_and_says_why():
    forge = Forge([pull()], [], GREEN, SAFE)
    forge.main_statuses = GREEN
    result = merge.run(forge, Board(), CONF, NOW)
    assert result[f"PR-7@{HEAD}"].startswith("held: no independent approval")
    assert not forge.merged


def test_a_head_that_moved_is_judged_on_its_current_state(monkeypatch):
    moved = pull(head={"sha": "c" * 40, "repo": {"full_name": SLUG}})
    forge = Forge([pull()], [approval()], GREEN, SAFE)
    forge.main_statuses = GREEN
    original = forge.call
    monkeypatch.setattr(
        forge, "call", lambda path: moved if "/pulls/7" in path else original(path)
    )
    merge.run(forge, Board(), CONF, NOW)
    assert not forge.merged


def test_a_red_main_pauses_merging_with_one_issue_assigned_to_the_lead():
    forge = Forge([pull()], [approval()], GREEN, SAFE)
    forge.main_statuses = [{"id": 1, "context": "campo/check", "status": "failure"}]
    board = Board()
    first = merge.run(forge, board, CONF, NOW)
    merge.run(forge, board, CONF, NOW)
    assert "paused" in first["autonomous_merge"]
    assert not forge.merged
    assert list(board.issues) == [f"main-red@{HEAD}"]
    issue = board.issues[f"main-red@{HEAD}"]
    assert issue["assigneeAgentId"] == LEAD
    assert issue["title"] == f"main is red at {HEAD[:12]}: fix or revert"


def test_a_main_without_a_check_pauses_only_after_the_timeout():
    forge = Forge([pull()], [approval()], GREEN, SAFE)
    board = Board()
    soon = merge.run(forge, board, CONF, NOW - timedelta(minutes=5))
    assert not board.issues
    assert "not green yet" not in soon.get("autonomous_merge", "")
    late = merge.run(forge, board, CONF, NOW + timedelta(minutes=31))
    assert "paused" in late["autonomous_merge"]
    assert list(board.issues) == [f"main-red@{HEAD}"]


def test_merging_resumes_when_main_is_green_and_the_issue_closes():
    forge = Forge([pull()], [approval()], GREEN, SAFE)
    board = Board()
    forge.main_statuses = [{"id": 1, "context": "campo/check", "status": "error"}]
    merge.run(forge, board, CONF, NOW)
    forge.main_statuses = [{"id": 2, "context": "campo/check", "status": "success"}]
    result = merge.run(forge, board, CONF, NOW)
    assert board.issues[f"main-red@{HEAD}"]["status"] == "done"
    assert result[f"PR-7@{HEAD}"].startswith("merged")


def test_a_pending_check_on_main_keeps_an_open_pause():
    forge = Forge([pull()], [approval()], GREEN, SAFE)
    board = Board()
    forge.main_statuses = [{"id": 1, "context": "campo/check", "status": "failure"}]
    merge.run(forge, board, CONF, NOW)
    forge.main_statuses = [{"id": 2, "context": "campo/check", "status": "pending"}]
    result = merge.run(forge, board, CONF, NOW)
    assert "not green yet" in result["autonomous_merge"]
    assert not forge.merged


def test_the_flag_off_does_nothing_at_all():
    forge = Forge([pull()], [approval()], GREEN, SAFE)
    off = merge.Conf(SLUG, "co", "proj", LEAD, enabled=False)
    assert merge.run(forge, Board(), off, NOW) == {"autonomous_merge": "off"}
    assert not forge.merged


def test_red_main_pause_dedupes_and_closes_when_board_drops_idempotency_key():
    """Real Paperclip does not return idempotencyKey on issue rows."""
    issues: list[dict[str, object]] = []

    def paperclip(
        path: str, payload: dict[str, object] | None = None, method: str = "GET"
    ) -> object:
        if payload is not None and method == "GET":
            method = "POST"
        if method == "GET":
            return list(issues)
        if method == "POST" and payload is not None:
            row: dict[str, object] = {
                "id": f"iss-{len(issues) + 1}",
                "title": payload["title"],
                "description": payload["description"],
                "assigneeAgentId": payload["assigneeAgentId"],
                "status": payload["status"],
            }
            issues.append(row)
            return row
        if method == "PATCH" and payload is not None:
            issue_id = path.rsplit("/", 1)[-1]
            for row in issues:
                if row["id"] == issue_id:
                    row.update(payload)
                    return row
        raise AssertionError((method, path, payload))

    forge = Forge([pull()], [approval()], GREEN, SAFE)
    forge.main_statuses = [{"id": 1, "context": "campo/check", "status": "failure"}]
    merge.run(forge, paperclip, CONF, NOW)
    merge.run(forge, paperclip, CONF, NOW)
    assert len(issues) == 1
    assert issues[0].get("status") == "todo"
    assert not forge.merged

    forge.main_statuses = [{"id": 2, "context": "campo/check", "status": "success"}]
    merge.run(forge, paperclip, CONF, NOW)
    assert issues[0].get("status") == "done"
    assert len(forge.merged) == 1


def test_fulfilled_requested_reviewer_who_approved_head_does_not_block():
    """Forgejo 15 still lists an approving reviewer in requested_reviewers."""
    pr = pull(requested_reviewers=[{"login": "reviewer-a"}])
    verdict = merge.eligible(
        merge.Facts(pr, [approval("reviewer-a")], GREEN, SAFE),
        repository=SLUG,
        enabled=True,
    )
    assert verdict.ok, verdict.reason


# --- configuration -------------------------------------------------------------


def test_the_flag_defaults_to_false():
    conf = delivery.parse({"reviewer_pool": "qa", "lead": LEAD})
    assert conf["autonomous_merge"] is False
    assert not merger.enabled(conf)
    assert not merger.enabled(None)


def test_the_flag_needs_only_a_boolean():
    assert delivery.parse(
        {"autonomous_merge": True, "lead": LEAD, "reviewer_pool": "qa"}
    )["autonomous_merge"]
    # A starter sandbox omits `lead`: apply fills in the project lead Campo
    # created, so the copy an owner starts from stays short.
    starter = delivery.parse({"autonomous_merge": True, "reviewer_pool": "qa"})
    assert starter["autonomous_merge"]
    assert "lead" not in starter
    with pytest.raises(ValueError, match="true or false"):
        delivery.parse({"autonomous_merge": "yes", "lead": LEAD, "reviewer_pool": "qa"})
    with pytest.raises(ValueError, match="main_check_timeout"):
        delivery.parse({"main_check_timeout": 0, "reviewer_pool": "qa"})


# --- the account and the allowlist, in both directions ---------------------------
