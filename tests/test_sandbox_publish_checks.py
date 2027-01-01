"""Exercise the local disclosure checks without a publication credential."""

import json
import shutil
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from control_plane.host.feedback.tenants import TenantDenylist
from control_plane.sandbox import publish_checks as checks
from control_plane.sandbox import publish_scan as scan
from control_plane.sandbox.handoff import git
from control_plane.sandbox.publish_evidence import Hold, Rules
from skills.field_feedback.field_feedback import CompanyData
from tests.test_field_feedback_cli import varied_planted_token
from tests.test_sandbox_publish_plan import collect, commit, merge, repos  # noqa: F401


@pytest.fixture
def candidate(repos):  # noqa: F811
    repo, _, target, out = repos
    for name in (
        ".github/owner_approval.py",
        ".github/owner-review-policy.json",
        ".github/CODEOWNERS",
        "control_plane/sandbox/update_protected.py",
        ".gitleaks.toml",
    ):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(Path(name).read_bytes())
    (repo / "README.md").write_text("publisher@example.test\n")
    (repo / "docs").mkdir()
    page = repo / "docs/page.md"
    page.write_bytes(b"old line\r\n")
    base = commit(repo, "policy")
    git(target.checkout, "fetch", str(repo), base)
    git(target.checkout, "switch", "--detach", base)
    page.write_bytes(b"new line\r\n")
    source = merge(repo, 2)
    snapshot = collect(repo, base)
    host = checks.Host(
        Rules("team/repo", frozenset({"reader"}), "checker"),
        "public/repo",
        "Public Author",
        "publisher@example.test",
        (),
        TenantDenylist(("PrivateCompany",), ("internal.example",), ("10.1.1.1",)),
    )
    request = checks.Request(
        snapshot, replace(target, base=base), source, "Update the guide"
    )
    client = Mock()
    pull = {
        "number": 2,
        "merged": True,
        "merge_commit_sha": source.merge,
        "head": {"sha": source.head},
        "title": "Private notes",
        "body": "Safe to publish: yes\nCloses public/repo#19",
        "labels": [],
        "base": {"ref": "main", "repo": {"full_name": "team/repo"}},
        "merged_at": "2026-01-01T00:00:00Z",
        "user": {"login": "writer"},
        "merged_by": {"login": "merger"},
    }
    client.call.side_effect = lambda url: (
        {"commit": {"id": source.merge}} if url.endswith("/main") else pull
    )
    return client, host, request, pull, out


def test_fresh_checks_stop_at_isolation(candidate, monkeypatch):
    client, host, request, pull, _ = candidate

    def pages(url):
        if "reviews" in url:
            return [
                {
                    "id": 1,
                    "user": {"login": "reader"},
                    "state": "APPROVED",
                    "submitted_at": "2025-12-31T23:59:59Z",
                    "stale": False,
                    "dismissed": False,
                    "commit_id": request.source.head,
                }
            ]
        return [
            {
                "id": 1,
                "context": "campo/check",
                "creator": {"login": "checker"},
                "status": "success",
                "url": "/api/v1/repos/team/repo/statuses/" + url.split("/")[-2],
            }
        ]

    client.request.side_effect = lambda method, url: Mock(
        status=200, data=pages(url), headers={"x-total-count": "1"}
    )
    seen = []
    monkeypatch.setattr(scan, "secrets", lambda repo, base, texts: seen.extend(texts))
    now = datetime(2026, 1, 2, tzinfo=UTC)
    assert "isolated environment" in checks.decide(client, host, request, now).hold
    values = [text.value for text in seen]
    assert "old line\r\n" in values
    assert "new line\r\n" in values
    assert "Closes #19" in values
    assert "proposal/2" in values
    assert "docs/page.md" in values
    assert "Private" not in str(values)
    assert str(values).count("Public Author") == 2
    assert (
        "hold list"
        in checks.decide(
            client, replace(host, extra_holds=("docs/*",)), request, now
        ).hold
    )
    pull["body"] = "Safe to publish: yes\nCloses #19"
    assert checks.reference(pull, request.source, host.upstream) == "Part of #19"
    for body in (
        "",
        "Safe to publish: yes\nSafe to publish: no",
        "Safe to publish: yes\nSecurity fix",
        "Embargoed",
    ):
        pull["body"] = body
        with pytest.raises(Hold):
            checks.reference(pull, request.source, host.upstream)


@pytest.mark.parametrize(
    "value",
    [
        "PrivateCompany",
        "internal.example",
        "10.1.1.1",
        "CAM-123",
        "pc-12",
        "/opt/knowledge/private",
        "http://forgejo:3000",
        "new@example.test",
        "-----BEGIN PRIVATE KEY-----",
    ],
)
def test_private_values_are_not_reported(tmp_path, value):
    git(tmp_path, "init")
    git(tmp_path, "config", "user.name", "Fixture")
    git(tmp_path, "config", "user.email", "fixture@example.test")
    commit(tmp_path, "empty")
    data = TenantDenylist(("PrivateCompany",), ("internal.example",), ("10.1.1.1",))
    with pytest.raises(Hold) as caught:
        scan.scan(tmp_path, "HEAD", data, [scan.Text("docs/test.md", value)])
    assert value not in str(caught.value)


def test_email_suffix_is_held_without_printing_it(candidate):
    _, _, request, _, _ = candidate
    target = request.target
    text = scan.Text("docs/page.md", "her@example.test")
    with pytest.raises(Hold) as caught:
        scan.check_site(target.checkout, target.base, CompanyData(), text)
    assert str(caught.value) == "New email address at docs/page.md:1"


def test_exact_upstream_email_passes(candidate):
    _, _, request, _, _ = candidate
    target = request.target
    text = scan.Text("docs/page.md", "publisher@example.test")
    scan.check_site(target.checkout, target.base, CompanyData(), text)


def test_scan_failures_and_safe_locations(candidate, monkeypatch):
    _, host, request, _, _ = candidate
    repo = request.target.checkout
    base = request.target.base
    texts = [scan.Text("docs/page.md", "innocent.example /usr/local/bin", 3)]
    with pytest.raises(Hold, match="denylist"):
        scan.scan(repo, base, TenantDenylist(), texts)
    with pytest.raises(Hold, match=r"Site data at docs/page\.md:2"):
        scan.scan(
            repo,
            base,
            host.denylist,
            [scan.Text("docs/page.md", "old\nprivatecompany", added=False)],
        )
    run = subprocess.run

    def stand_in(args, **kwargs):
        if args[0] != "gitleaks":
            return run(args, **kwargs)
        assert (
            Path(args[args.index("--config") + 1]).read_bytes()
            == Path(".gitleaks.toml").read_bytes()
        )
        (kwargs["cwd"] / "report.json").write_text(
            json.dumps([{"File": "input/0", "StartLine": 1}])
        )
        return subprocess.CompletedProcess(args, 10)

    monkeypatch.setattr(subprocess, "run", stand_in)
    with pytest.raises(Hold, match=r"Secret at docs/page\.md:3"):
        scan.scan(repo, base, host.denylist, texts)


def test_policy_and_mode(candidate):
    _, _, request, _, _ = candidate
    repo = request.target.checkout
    base = request.target.base
    page = repo / "docs/page.md"
    page.chmod(0o755)
    executable = commit(repo, "mode")
    with pytest.raises(Hold, match="owner review"):
        checks.owner_paths(repo, base, executable, ())
    page.chmod(0o644)
    page.rename(repo / "docs/quality.md")
    protected = commit(repo, "rename")
    with pytest.raises(Hold, match="owner review"):
        checks.owner_paths(repo, base, protected, ())
    page.write_bytes(b"bad\x00")
    binary = commit(repo, "binary")
    with pytest.raises(Hold, match="Binary"):
        scan.changed_text(repo, base, binary, "docs/page.md", request.target.max_bytes)


@pytest.mark.parametrize(
    "failure", [FileNotFoundError(), subprocess.TimeoutExpired("gitleaks", 1)]
)
def test_scanner_errors_hold(candidate, monkeypatch, failure):
    _, host, request, _, _ = candidate
    run = subprocess.run

    def unavailable(args, **kwargs):
        if args[0] == "gitleaks":
            raise failure
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", unavailable)
    with pytest.raises(Hold, match="unavailable or timed out"):
        scan.scan(
            request.target.checkout,
            request.target.base,
            host.denylist,
            [scan.Text("title", "Guide")],
        )


@pytest.mark.skipif(shutil.which("gitleaks") is None, reason="Gitleaks not installed")
def test_real_scanner_uses_base_rules(candidate):
    _, _, request, _, _ = candidate
    repo, base = request.target.checkout, request.target.base
    clean = scan.Text("title", "Update the guide")
    scan.secrets(repo, base, [clean])
    planted = scan.Text("guide", f"note\ntoken = {varied_planted_token()}\n", first=8)
    with pytest.raises(Hold, match=r"^Secret at guide:9$"):
        scan.secrets(repo, base, [clean, planted])
