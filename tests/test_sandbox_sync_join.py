"""Repository sync against a local bare repository that stands in for Forgejo."""

from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from control_plane.sandbox import forge, sync_join, sync_review, team
from control_plane.sandbox.handoff import BASE_REF, git, seed
from control_plane.sandbox.services import Api

IDENTITY = ("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid")


class FakeApi(Api):
    """Keeps pull requests in memory; commits and branches live in a real bare repo."""

    def __init__(self, remote: Path):
        super().__init__("http://127.0.0.1:3000")
        self.authenticate("owner", "fixture")
        self.remote = remote
        self.pulls: list[dict[str, Any]] = []

    def call(self, path, body=None, *, method=None, form=False):
        if path.endswith("/merge"):
            return self.merge(int(path.split("/")[-2]), body["head_commit_id"])
        if method == "PATCH":
            self.pulls[int(path.rsplit("/", 1)[1]) - 1].update(body)
            return None
        sha = git(self.remote, "rev-parse", "refs/heads/" + body["head"])
        pull = {
            "number": len(self.pulls) + 1,
            "state": "open",
            "merged": False,
            "head": {"ref": body["head"], "sha": sha},
            "base": {"ref": "main"},
            "body": body["body"],
        }
        self.pulls.append(pull)
        return pull

    def merge(self, number, head):
        # Forgejo's fast-forward-only merge refuses a head that doesn't contain main.
        git(self.remote, "merge-base", "--is-ancestor", BASE_REF, head)
        git(self.remote, "update-ref", BASE_REF, head)
        self.pulls[number - 1].update(state="closed", merged=True)


class FakeForge(forge.Repository):
    api: FakeApi

    @property
    def origin(self):
        return str(self.api.remote)

    @property
    def headers(self):
        return ""

    def require_actions_policy(self):
        pass

    def protect(self, *, create=False):
        pass

    def pages(self, path):
        return self.api.pulls if path == "/pulls?state=all" else []


class World:
    def __init__(self, root: Path):
        self.root, self.runs = root, 0
        self.owner, self.agent = root / "owner", root / "agent"
        self.remote = root / "forgejo.git"
        git(root, "init", "--bare", "--initial-branch=main", str(self.remote))
        git(root, "init", "--initial-branch=main", str(self.owner))
        self.base = self.commit(self.owner, {"app.txt": "one\n"}, "Import")
        git(self.owner, "push", str(self.remote), "main")
        git(root, "clone", str(self.remote), str(self.agent))
        self.forge = FakeForge(FakeApi(self.remote), "app", "fixture")

    def commit(self, repo, files, subject):
        for name, content in files.items():
            (repo / name).write_text(content)
        git(repo, "add", "--all")
        git(repo, *IDENTITY, "commit", "--message", subject)
        return git(repo, "rev-parse", "HEAD")

    def merged_in_sandbox(self, files, subject):
        git(self.agent, "pull", "--ff-only")
        commit = self.commit(self.agent, files, subject)
        git(self.agent, "push", "origin", "main")
        return commit

    def main(self):
        return git(self.remote, "rev-parse", BASE_REF)

    def sync(self, head, base=None, pending=None):
        self.runs += 1
        scratch = self.root / f"scratch-{self.runs}"
        scratch.mkdir()
        bundle = self.root / f"source-{self.runs}.bundle"
        seed(self.owner, head, bundle)
        selection = (head, pending)
        return forge.sync(self.forge, scratch, base or self.base, selection, bundle)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_republished_work_gets_a_clean_join(world, monkeypatch):
    sandbox = world.merged_in_sandbox({"app.txt": "two\n"}, "Agent work")
    files = {"app.txt": "two\n", "new.txt": "n\n"}
    head = world.commit(world.owner, files, "Cleaned-up work")

    proposed = world.sync(head)

    assert proposed["merged"] is False
    assert proposed["head"] == head
    assert proposed["report"] == "The incoming content has every sandbox change."
    assert world.main() == sandbox
    joined = world.forge.api.pulls[0]["head"]["sha"]
    parents = git(world.remote, "show", "--no-patch", "--format=%P", joined)
    assert parents.split() == [sandbox, head]
    tree = git(world.owner, "rev-parse", head + "^{tree}")
    assert sync_join.tree(world.remote, joined) == tree
    assert world.sync(head, pending=head)["number"] == 1  # a rerun reuses it

    monkeypatch.setattr(forge, "approval", lambda *args: "approved")
    assert world.sync(head, pending=head)["merged"] is True
    assert world.main() == joined
    assert world.sync(head) == {"merged": True, "head": head, "joined": True}

    # The owner never fetched the joining commit, so the next update joins too.
    later = world.commit(world.owner, {"new.txt": "more\n"}, "Later work")
    result = world.sync(later, base=head)
    assert result["merged"] is True
    assert result["report"] == "The incoming content has every sandbox change."


def test_sandbox_only_changes_are_reported_and_nothing_merges(world):
    world.merged_in_sandbox({"app.txt": "two\n"}, "Published work")
    sandbox = world.merged_in_sandbox({"only.txt": "keep me\n"}, "Unpublished work")
    head = world.commit(world.owner, {"app.txt": "two\n"}, "Cleaned-up work")

    result = world.sync(head)

    for text in (result["report"], world.forge.api.pulls[0]["body"]):
        assert "only.txt (added in the sandbox, missing)" in text
        assert "Unpublished work" in text
        assert "app.txt" not in text
    assert result["merged"] is False
    assert world.main() == sandbox


def test_the_review_task_repeats_the_join_report(tmp_path, monkeypatch):
    (tmp_path / team.POLICY).write_text('{"companyId": "c", "projectId": "p"}')
    api = Mock()
    api.object.return_value = {"leadAgentId": "lead"}
    api.call.return_value = {"projectId": "p"}
    monkeypatch.setattr(team, "paperclip_owner", lambda *args: api)
    pull = {"number": 1, "join_report": "only.txt is missing"}

    sync_review.request(tmp_path, "app", pull, "a" * 40, "b" * 40)

    description = api.call.call_args.args[1]["description"]
    assert "join incoming history" in description
    assert "only.txt is missing" in description


def test_a_file_both_sides_changed_differently_is_reported(world):
    world.merged_in_sandbox({"app.txt": "sandbox\n"}, "Sandbox edit")
    head = world.commit(world.owner, {"app.txt": "owner\n"}, "Owner edit")

    report = world.sync(head)["report"]

    assert "app.txt (changed differently on both sides)" in report
    assert "Sandbox edit" in report


def test_a_moved_main_replaces_the_stale_join(world):
    world.merged_in_sandbox({"app.txt": "two\n"}, "Agent work")
    head = world.commit(world.owner, {"app.txt": "two\n", "n": "n\n"}, "Cleaned up")
    world.sync(head)
    world.merged_in_sandbox({"late.txt": "late\n"}, "Merged while waiting")

    result = world.sync(head, pending=head)

    assert [pull["state"] for pull in world.forge.api.pulls] == ["closed", "open"]
    assert result["number"] == 2
    assert "late.txt" in result["report"]


def test_a_closed_join_stays_closed(world):
    world.merged_in_sandbox({"app.txt": "sandbox\n"}, "Sandbox edit")
    head = world.commit(world.owner, {"app.txt": "owner\n"}, "Owner edit")
    world.sync(head)
    world.forge.api.pulls[0]["state"] = "closed"

    assert world.sync(head) == {"merged": False, "closed": True, "head": head}
    assert len(world.forge.api.pulls) == 1


def test_histories_that_fast_forward_are_not_joined(world):
    head = world.commit(world.owner, {"app.txt": "two\n"}, "Owner work")

    result = world.sync(head)

    assert "report" not in result
    assert world.forge.api.pulls[0]["head"] == {
        "ref": f"campo-sync/{head}",
        "sha": head,
    }
    assert world.main() == world.base


def test_a_sandbox_that_is_only_ahead_is_left_alone(world):
    sandbox = world.merged_in_sandbox({"only.txt": "x\n"}, "Unpublished work")

    with pytest.raises(ValueError, match="Unpublished work"):
        world.sync(world.base)

    assert world.forge.api.pulls == []
    assert world.main() == sandbox
