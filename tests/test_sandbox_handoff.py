"""Exercise Git handoff with real repositories and no network."""

import json
import subprocess

import pytest

from control_plane.sandbox import cli, handoff, instance


def repository(path):
    path.mkdir()
    handoff.git(path, "init", "--initial-branch=main")
    handoff.git(path, "config", "user.name", "Local fixture")
    handoff.git(path, "config", "user.email", "local@example.test")
    (path / "README").write_text("Original revision\n")
    handoff.git(path, "add", "README")
    handoff.git(path, "commit", "-m", "Starting revision")
    return path


def test_import_bundle_uses_selected_history_without_local_files(tmp_path):
    checkout = repository(tmp_path / "checkout")
    base = handoff.git(checkout, "rev-parse", "HEAD")
    handoff.git(checkout, "branch", "separate")
    handoff.git(checkout, "remote", "add", "origin", "https://example.test/private")
    (checkout / ".env").write_text("untracked-data")
    bundle = tmp_path / "seed.bundle"

    assert handoff.seed(checkout, base, bundle) == base
    assert (
        handoff.git(checkout, "bundle", "list-heads", str(bundle))
        == f"{base} refs/heads/main"
    )
    target = tmp_path / "fresh"
    target.mkdir()
    handoff.git(target, "init", "--bare")
    handoff.git(target, "fetch", "--", str(bundle), "refs/heads/main:refs/heads/main")
    assert handoff.git(target, "ls-tree", "--name-only", base) == "README"
    assert handoff.git(target, "remote") == ""


def test_collect_multiple_repositories_and_refuse_mismatched_tree(tmp_path):
    source = tmp_path / "handoff"
    source.mkdir()
    records = {}
    for name in ("app", "examples"):
        checkout = repository(tmp_path / name)
        base = handoff.git(checkout, "rev-parse", "HEAD")
        handoff.git(checkout, "switch", "-c", "candidate")
        (checkout / "README").write_text(f"Updated {name}\n")
        handoff.git(checkout, "commit", "-am", "Candidate revision")
        head = handoff.git(checkout, "rev-parse", "HEAD")
        tree = handoff.git(checkout, "rev-parse", "HEAD^{tree}")
        handoff.git(
            checkout,
            "bundle",
            "create",
            str(source / f"{name}.bundle"),
            "refs/heads/main",
            "refs/heads/candidate",
        )
        records[name] = {"branch": "feature", "base": base, "head": head, "tree": tree}
    manifest = source / "repos.json"
    manifest.write_text(json.dumps({"version": 1, "repositories": records}))
    destination = tmp_path / "review"

    handoff.collect(source, destination)

    for name, record in records.items():
        review = destination / f"{name}.git"
        assert handoff.git(review, "rev-parse", "candidate^{tree}") == record["tree"]
        assert handoff.git(review, "rev-parse", "main") == record["base"]
        assert handoff.git(review, "remote") == ""
        assert handoff.git(review, "branch", "--list", "submission") == ""

    records["examples"]["tree"] = records["app"]["tree"]
    manifest.write_text(json.dumps({"version": 1, "repositories": records}))
    refused = tmp_path / "refused"
    with pytest.raises(ValueError, match="tree"):
        handoff.collect(source, refused)
    assert not refused.exists()


def test_collect_submission_uses_host_author_and_keeps_original(tmp_path, monkeypatch):
    checkout = repository(tmp_path / "sandbox")
    author_checkout = repository(tmp_path / "owner")
    handoff.git(author_checkout, "config", "user.name", "Repo owner")
    handoff.git(author_checkout, "config", "user.email", "owner@example.test")
    handoff.git(checkout, "switch", "-c", "candidate")
    handoff.git(checkout, "commit", "--allow-empty", "-m", "Main change")
    handoff.git(checkout, "switch", "-c", "side", "main")
    (checkout / "README").write_text("Edited in the sandbox\n")
    handoff.git(checkout, "commit", "-am", "Side change")
    handoff.git(checkout, "switch", "candidate")
    handoff.git(checkout, "merge", "--no-edit", "side")

    source = tmp_path / "handoff"
    source.mkdir()
    handoff.git(
        checkout, "bundle", "create", str(source / "app.bundle"), "main", "candidate"
    )
    record = {
        "branch": "feature",
        "base": handoff.git(checkout, "rev-parse", "main"),
        "head": handoff.git(checkout, "rev-parse", "candidate"),
        "tree": handoff.git(checkout, "rev-parse", "candidate^{tree}"),
    }
    (source / "repos.json").write_text(
        json.dumps({"version": 1, "repositories": {"app": record}})
    )
    destination = tmp_path / "review"
    monkeypatch.setattr(
        "sys.argv",
        [
            "campo",
            "sandbox",
            "repo",
            "collect",
            str(source),
            "--into",
            str(destination),
            "--author-from",
            str(author_checkout),
        ],
    )
    cli.main()

    review = destination / "app.git"
    assert handoff.git(review, "rev-parse", "candidate") == record["head"]
    assert handoff.git(review, "rev-parse", "submission^{tree}") == record["tree"]
    assert handoff.git(review, "rev-parse", "main") == record["base"]
    assert (
        len(handoff.git(review, "show", "-s", "--format=%P", "submission").split()) == 2
    )
    assert handoff.git(
        review, "log", "--topo-order", "--format=%T%n%B", "main..submission"
    ) == handoff.git(
        review, "log", "--topo-order", "--format=%T%n%B", "main..candidate"
    )
    assert (
        handoff.git(
            review, "log", "--format=%an <%ae> / %cn <%ce>", "main..submission"
        ).splitlines()
        == ["Repo owner <owner@example.test> / Repo owner <owner@example.test>"] * 3
    )


def test_import_retry_keeps_the_same_admission(tmp_path, monkeypatch):
    calls = []
    checkout = repository(tmp_path / "checkout")
    base = handoff.git(checkout, "rev-parse", "HEAD")

    def transfer(action, alias, commit, operation, *, upload):
        assert (action, alias, commit) == ("add", "app", base)
        assert upload.is_file()
        calls.append(operation)
        if len(calls) == 1:
            raise RuntimeError("interrupted before the Git push")

    lab = cli.Sandbox("limactl", tmp_path, "campo-fixture")
    lab.state.write_text(json.dumps({"instance_id": "fixture"}))
    monkeypatch.setattr(lab, "repo", transfer)
    with pytest.raises(RuntimeError, match="interrupted"):
        handoff.add(lab, "app", checkout, "HEAD")
    record = lab.repository_state / "app.json"
    pending = json.loads(record.read_text())
    assert pending == {"base": base, "operation": calls[0], "ready": False}
    with pytest.raises(ValueError, match="Finish importing"):
        handoff.export(lab, ["app=feature"], [f"app={base}"], tmp_path / "handoff")

    handoff.add(lab, "app", checkout, "HEAD")
    assert calls == [pending["operation"], pending["operation"]]
    assert json.loads(record.read_text()) == {**pending, "ready": True}


def test_closed_sync_clears_pending_without_advancing_base(tmp_path, monkeypatch):
    checkout = repository(tmp_path / "checkout")
    base = handoff.git(checkout, "rev-parse", "HEAD")
    handoff.git(checkout, "commit", "--allow-empty", "-m", "Rejected revision")
    rejected = handoff.git(checkout, "rev-parse", "HEAD")
    handoff.git(checkout, "commit", "--allow-empty", "-m", "Corrected revision")
    corrected = handoff.git(checkout, "rev-parse", "HEAD")
    lab = cli.Sandbox("limactl", tmp_path, "campo-fixture")
    lab.state.write_text(json.dumps({"instance_id": "fixture"}))
    lab.repository_state.mkdir()
    record = lab.repository_state / "app.json"
    binding = {"base": base, "operation": "fixture", "ready": True}
    record.write_text(json.dumps({**binding, "pending": rejected}))

    def transfer(action, alias, commit, operation, *revisions, upload):
        head, *pending = revisions
        assert (action, alias, commit, operation) == ("sync", "app", base, "fixture")
        assert upload.is_file()
        if head == corrected:
            assert pending == [rejected]
            return json.dumps(
                {"head": head, "merged": False, "owner": "owner", "number": 2}
            )
        assert head == rejected
        assert not pending
        return json.dumps({"head": head, "merged": False, "closed": True})

    monkeypatch.setattr(lab, "repo", transfer)
    handoff.sync(lab, "app", checkout, corrected)
    assert json.loads(record.read_text()) == {**binding, "pending": corrected}
    record.write_text(json.dumps({**binding, "pending": rejected}))
    handoff.sync(lab, "app", checkout, rejected)
    assert json.loads(record.read_text()) == binding


def test_import_shows_progress_before_guest_provisioning(tmp_path, monkeypatch, capsys):
    source = repository(tmp_path / "checkout")
    lab = cli.Sandbox("limactl", tmp_path, "campo-fixture")
    lab.state.write_text(
        json.dumps({"instance_id": "fixture", "ports": {"forgejo": 3300}})
    )
    monkeypatch.setattr(lab, "instance_status", lambda: "Running")
    monkeypatch.setattr(instance, "command", lambda *args, **kwargs: b"")

    def guest(*args, capture=False, data=None):
        if args[0] == "mktemp":
            return b"/tmp/import\n"
        if args[0] == "env" and args[-1] != "lock":
            assert args[-6:-2] == ("forge", "add", "3300", "app")
            assert not capture
            assert data
            assert capsys.readouterr().out.splitlines() == [
                "Preparing a Git bundle for app...",
                "Sending app to the sandbox...",
                "Importing app into Forgejo...",
            ]
        return b""

    monkeypatch.setattr(lab, "guest", guest)
    handoff.add(lab, "app", source, "HEAD")
    assert "into sandbox Forgejo." in capsys.readouterr().out


def test_export_refuses_a_different_head_even_when_the_bundle_is_valid(
    tmp_path, monkeypatch
):
    checkout = repository(tmp_path / "checkout")
    base = handoff.git(checkout, "rev-parse", "HEAD")
    handoff.git(checkout, "switch", "-c", "candidate")
    (checkout / "README").write_text("New revision\n")
    handoff.git(checkout, "commit", "-am", "Candidate")

    def transfer(*_args, download):
        handoff.git(
            checkout,
            "bundle",
            "create",
            str(download),
            handoff.BASE_REF,
            handoff.RESULT_REF,
        )

    lab = cli.Sandbox("limactl", tmp_path, "campo-fixture")
    lab.state.write_text(json.dumps({"instance_id": "fixture"}))
    monkeypatch.setattr(lab, "repo", transfer)
    lab.repository_state.mkdir()
    record = lab.repository_state / "app.json"
    record.write_text(json.dumps({"base": base, "operation": "fixture", "ready": True}))
    destination = tmp_path / "handoff"
    with pytest.raises(ValueError, match="Bundle refs do not match"):
        handoff.export(lab, ["app=feature"], [f"app={base}"], destination)
    assert not destination.exists()


def test_git_timeout_describes_operation_without_dumping_command(tmp_path, monkeypatch):
    def slow(command, *, timeout, **_kwargs):
        assert timeout == 900
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(subprocess, "run", slow)
    with pytest.raises(RuntimeError, match="Git fetch timed out after 15 minutes"):
        handoff.git(tmp_path, "fetch", "example")


@pytest.mark.parametrize(
    ("verdict", "expected"),
    [
        ("pending", "needs an approval"),
        ("changes_requested", "requested changes"),
        ("check_pending", "campo/check is pending"),
        ("check_failure", "campo/check failed"),
        ("check_error", "campo/check reported an error"),
    ],
)
def test_waiting_message_names_the_current_gate(verdict, expected):
    message = handoff.waiting(
        "app", {"owner": "team", "number": 25, "review": verdict, "task": "APP-1"}
    )
    assert "team/app PR #25" in message
    assert expected in message
    if verdict.startswith("check_"):
        assert "is approved" in message
        assert "needs an approval" not in message
        assert "when campo/check passes" in message
