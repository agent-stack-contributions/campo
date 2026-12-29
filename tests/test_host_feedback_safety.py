"""Regression tests for the host feedback safety review."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.host import cli, config, render
from control_plane.host.feedback import bridge as feedback_cli
from control_plane.host.feedback.config import FeedbackRuntimeConfig
from control_plane.host.feedback.security import (
    GitHubFeedbackTransport,
    OpenIssue,
    scan_draft,
)
from control_plane.host.feedback.store import MAX_PENDING_REVIEWS
from control_plane.host.feedback.tenants import tenant_denylist
from skills.field_feedback import field_feedback as field_scanner
from tests.test_host_feedback import (
    ROOT,
    FakeTransport,
    _feedback,
    _host_dict,
    _service,
    _write_host,
)


def test_unknown_writes_consume_the_daily_limit(tmp_path: Path) -> None:
    class UnknownTransport(FakeTransport):
        def create_issue(self, repo: str, title: str, body: str) -> dict[str, int]:
            self.calls.append(("create", repo, title, body))
            raise field_scanner.DeliveryOutcomeUnknown("synthetic timeout")

    transport = UnknownTransport()
    service = _service(tmp_path, transport, mode="publish", daily_limit=1)
    results = [
        service.report("lead", f"Friction {index}", f"Generic report {index}.")
        for index in range(5)
    ]
    assert results[0]["status"] == "outcome_unknown"
    assert all(result["status"] == "rate_limited" for result in results[1:])
    assert len([call for call in transport.calls if call[0] == "create"]) == 1


def test_concurrent_review_publication_creates_only_one_issue(
    tmp_path: Path,
) -> None:
    transport = FakeTransport()
    service = _service(tmp_path, transport)
    queued = service.report("lead", "Platform friction", "The bridge times out.")
    barrier = threading.Barrier(2)

    def publish() -> dict[str, Any]:
        barrier.wait(timeout=5)
        return service.publish_review(queued["review_id"], confirmed=True)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(publish) for _ in range(2)]
        results = [future.result(timeout=10) for future in futures]
    assert {result["status"] for result in results} == {"published", "duplicate"}
    assert len([call for call in transport.calls if call[0] == "create"]) == 1


def test_tenants_allow_public_words_but_block_ids_paths_and_terms(
    tmp_path: Path,
) -> None:
    raw = _host_dict(tmp_path)
    raw["git_provider"] = {"kind": "github", "repository": "acme/campo"}
    raw["hermes"]["profiles"][1]["id"] = "wolfgang-tenantco"
    raw["hermes"]["profiles"][1]["name"] = "Reviewer"
    raw["feedback"] = _feedback(tmp_path, blocked_terms=["operator-secret"])
    path = tmp_path / "host.yml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    loaded = config.load(path)
    denylist = tenant_denylist(loaded)
    assert "acme/campo" in denylist.names
    assert "acme" in denylist.names
    assert "wolfgang-tenantco" in denylist.names
    assert "operator-secret" in denylist.names
    assert "campo" not in denylist.names
    assert "Reviewer" not in denylist.names

    def clean_scanner(_text: str) -> field_scanner.ScanResult:
        return field_scanner.ScanResult()

    for text in ("Campo host apply hangs", "The reviewer times out waiting"):
        result = scan_draft(text, "Generic details.", denylist, scanner=clean_scanner)
        assert result.clean, result
    for text in ("acme/campo", "acme", "wolfgang-tenantco", "operator-secret"):
        result = scan_draft(text, "Generic details.", denylist, scanner=clean_scanner)
        assert not result.clean, text


def test_scanner_error_asks_operator_to_fix_scanner(tmp_path: Path) -> None:
    transport = FakeTransport()
    service = _service(tmp_path, transport)

    def broken_scanner(_text: str) -> field_scanner.ScanResult:
        return field_scanner.ScanResult(error="secret scanner could not run")

    service.scanner = broken_scanner
    result = service.report("lead", "Platform friction", "The bridge times out.")
    assert result["status"] == "rejected"
    assert result["error"] == "scan_unavailable"
    assert "campo host doctor" in result["instruction"]
    assert not result["instruction"].lower().startswith("rewrite")
    assert transport.calls == []


def test_unreadable_state_returns_structured_error(tmp_path: Path) -> None:
    service = _service(tmp_path, FakeTransport())
    service.store.root.mkdir(parents=True)
    service.store.state_file.write_text("{not json", encoding="utf-8")
    result = service.report("lead", "Platform friction", "The bridge times out.")
    assert result["status"] == "delivery_unavailable"
    assert result["error"] == "state_unavailable"
    assert "state file" in result["instruction"]


def test_review_queue_has_a_pending_cap(tmp_path: Path) -> None:
    service = _service(tmp_path, FakeTransport(), daily_limit=1)
    results = [
        service.report("lead", f"Queue {index}", f"Generic body {index}.")
        for index in range(MAX_PENDING_REVIEWS + 1)
    ]
    assert all(result["status"] == "queued" for result in results[:-1])
    assert results[-1]["status"] == "rate_limited"
    assert results[-1]["error"] == "review_queue_full"
    assert len(service.queued_reviews()) == MAX_PENDING_REVIEWS


def test_open_issue_with_null_body_is_deduplicated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeResponse:
        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def getcode(self) -> int:
            return 200

        def read(self, _limit: int) -> bytes:
            return json.dumps(
                [{"number": 7, "title": "Platform friction", "body": None}]
            ).encode()

    class FakeOpener:
        def open(self, _request: Any, timeout: float) -> FakeResponse:
            return FakeResponse()

    transport = GitHubFeedbackTransport("synthetic-token")
    monkeypatch.setattr(transport._client, "opener", FakeOpener())
    assert transport.list_open_issues("synthetic/repo") == [
        OpenIssue(7, "Platform friction", "")
    ]


def test_apply_restarts_feedback_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded = config.load(_write_host(tmp_path, _feedback(tmp_path)))
    rendered = render.render_all(loaded, systemd_dir=tmp_path / "units", repo_root=ROOT)
    calls: list[list[str]] = []

    def fake_run(
        cmd: list[str], check: bool = False
    ) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli, "_systemd_user_linger", lambda: (True, "Linger=yes"))
    monkeypatch.setattr(
        cli, "sync_host_paperclip_agents_if_configured", lambda _cfg: None
    )
    monkeypatch.setattr(subprocess, "run", fake_run)
    cli._apply_live(loaded, rendered)  # pylint: disable=protected-access
    unit = rendered["feedback_units"][0]
    assert ["/usr/bin/systemctl", "--user", "restart", unit] in calls


def test_doctor_checks_gitleaks_for_feedback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded = config.load(_write_host(tmp_path, _feedback(tmp_path)))
    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "ok"))
    monkeypatch.setattr(cli, "_tcp_open", lambda *_args: True)
    monkeypatch.setattr(cli, "_doctor_profile_env_files", lambda _cfg: [])
    monkeypatch.setattr(cli, "_doctor_paperclip_profiles", lambda _profiles: [])
    monkeypatch.setattr(cli, "doctor_discussions", lambda _cfg: [])
    monkeypatch.setattr(cli, "doctor_scorecard", lambda _cfg: [])
    monkeypatch.setattr(cli, "doctor_internal_tls", lambda _cfg: [])
    monkeypatch.setattr(cli, "doctor_hiring", lambda _cfg: [])
    monkeypatch.setattr(cli, "check_systemd_linger", lambda: None)
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: None if name == "gitleaks" else f"/usr/bin/{name}",
    )
    results = {result.component: result for result in cli.run_doctor(loaded)}
    assert not results["feedback"].ok
    assert results["feedback"].check == "gitleaks binary"
    assert "not found" in results["feedback"].detail
    assert "Install gitleaks" in results["feedback"].fix
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    results = {result.component: result for result in cli.run_doctor(loaded)}
    assert results["feedback"].ok


@pytest.mark.parametrize(
    "profile_id",
    [
        "review",
        "engineering",
        "quality",
        "build",
        "lead",
        "architect",
        "architecture",
        "reviewer",
        "researcher",
        "analyst",
        "evaluator",
        "product",
        "maintenance",
    ],
)
def test_shipped_example_profile_words_are_not_tenant_names(
    tmp_path: Path, profile_id: str
) -> None:
    raw = _host_dict(tmp_path)
    raw["hermes"]["profiles"] = [
        {
            "id": profile_id,
            "name": profile_id,
            "role": "lead",
            "port": 8642,
            "model": "m",
        }
    ]
    raw["feedback"] = _feedback(tmp_path, profiles=["*"])
    path = tmp_path / "host.yml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    denylist = tenant_denylist(config.load(path))
    assert profile_id not in denylist.names

    def clean_scanner(_text: str) -> field_scanner.ScanResult:
        return field_scanner.ScanResult()

    result = scan_draft(
        f"{profile_id} queue stalls after restart",
        "Generic details.",
        denylist,
        scanner=clean_scanner,
    )
    assert result.clean, result


def test_single_label_public_hostnames_are_exempt_but_urls_stay_blocked(
    tmp_path: Path,
) -> None:
    raw = _host_dict(tmp_path)
    raw["name"] = "campo"
    raw["paperclip"]["public_url"] = "http://paperclip:3100"
    raw["git_provider"] = {
        "kind": "github",
        "url": "http://db.campo.internal",
        "repository": "acme/campo",
    }
    raw["feedback"] = _feedback(tmp_path)
    path = tmp_path / "host.yml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    denylist = tenant_denylist(config.load(path))
    assert "paperclip" not in denylist.hostnames
    assert "db.campo.internal" in denylist.hostnames

    def clean_scanner(_text: str) -> field_scanner.ScanResult:
        return field_scanner.ScanResult()

    for text in ("Campo host apply hangs", "Paperclip wake is lost"):
        result = scan_draft(text, "Generic details.", denylist, scanner=clean_scanner)
        assert result.clean, result
    for text in ("http://paperclip:3100", "db.campo.internal"):
        result = scan_draft(text, "Generic details.", denylist, scanner=clean_scanner)
        assert not result.clean, text


def test_render_only_then_apply_disables_removed_feedback_and_preserves_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unit_dir = tmp_path / "units"
    enabled = config.load(_write_host(tmp_path, _feedback(tmp_path)))
    enabled_rendered = render.render_all(enabled, systemd_dir=unit_dir, repo_root=ROOT)
    unit = enabled_rendered["feedback_units"][0]
    runtime = Path(enabled_rendered["feedback_runtime"])
    state_dir = runtime.parent
    state_file = state_dir / "state.json"
    review_file = state_dir / "review" / "queued.json"
    review_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text('{"reports": []}', encoding="utf-8")
    review_file.write_text('{"queued": true}', encoding="utf-8")

    # Removing the whole feedback block must disable the old unit, not just skip
    # rendering a new one. The queue and state remain available for re-enable.
    path = tmp_path / "host.yml"
    path.write_text(yaml.safe_dump(_host_dict(tmp_path)), encoding="utf-8")
    rendered_by_cli: list[dict[str, Any]] = []
    real_render_all = render.render_all

    def render_for_test(cfg: config.HostConfig, **kwargs: Any) -> dict[str, Any]:
        rendered = real_render_all(cfg, systemd_dir=unit_dir, repo_root=ROOT, **kwargs)
        rendered_by_cli.append(rendered)
        return rendered

    monkeypatch.setattr(cli, "render_all", render_for_test)
    cli.main(["apply", "--render-only", str(path)])
    rendered = rendered_by_cli[-1]
    assert rendered["feedback_units_to_disable"] == [unit]
    # Render-only leaves the old unit present for the later live apply.
    assert (unit_dir / unit).is_file()
    assert runtime.is_file()
    assert state_file.read_text(encoding="utf-8") == '{"reports": []}'
    assert review_file.read_text(encoding="utf-8") == '{"queued": true}'

    calls: list[list[str]] = []

    def fake_run(
        cmd: list[str], check: bool = False
    ) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli, "_systemd_user_linger", lambda: (True, "Linger=yes"))
    monkeypatch.setattr(
        cli, "sync_host_paperclip_agents_if_configured", lambda _cfg: None
    )
    monkeypatch.setattr(subprocess, "run", fake_run)
    cli.main(["apply", str(path)])
    assert ["/usr/bin/systemctl", "--user", "disable", "--now", unit] in calls
    assert not (unit_dir / unit).exists()
    assert not runtime.exists()
    assert state_file.read_text(encoding="utf-8") == '{"reports": []}'
    assert review_file.read_text(encoding="utf-8") == '{"queued": true}'


def test_operator_review_returns_structured_error_for_corrupt_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    loaded = config.load(_write_host(tmp_path, _feedback(tmp_path)))
    rendered = render.render_all(loaded, systemd_dir=tmp_path / "units", repo_root=ROOT)
    runtime = Path(rendered["feedback_runtime"])
    (runtime.parent / "state.json").write_text("{not json", encoding="utf-8")
    assert feedback_cli.main(["review", "--runtime", str(runtime)]) == 2
    captured = capsys.readouterr()
    assert "feedback state could not be read" in captured.err
    assert "{not json" not in captured.err


def test_manifest_records_resolved_gitleaks_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: (
            "/opt/scanner/gitleaks" if name == "gitleaks" else f"/usr/bin/{name}"
        ),
    )
    loaded = config.load(_write_host(tmp_path, _feedback(tmp_path)))
    rendered = render.render_all(loaded, systemd_dir=tmp_path / "units", repo_root=ROOT)
    runtime_path = Path(rendered["feedback_runtime"])
    manifest = json.loads(runtime_path.read_text(encoding="utf-8"))
    assert manifest["gitleaks_executable"] == "/opt/scanner/gitleaks"
    runtime = FeedbackRuntimeConfig.from_manifest(runtime_path)
    assert runtime.gitleaks_executable == "/opt/scanner/gitleaks"


def test_service_uses_manifest_scanner_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path, FakeTransport())
    service.config = replace(
        service.config, gitleaks_executable="/opt/scanner/gitleaks"
    )
    service.scanner = None
    calls: list[str] = []

    def clean_scanner(
        _text: str, executable: str = "gitleaks"
    ) -> field_scanner.ScanResult:
        calls.append(executable)
        return field_scanner.ScanResult()

    monkeypatch.setattr(field_scanner, "run_gitleaks", clean_scanner)
    result = service.report("lead", "Platform friction", "The bridge times out.")
    assert result["status"] == "queued"
    assert calls == ["/opt/scanner/gitleaks"]


def test_create_issue_oserror_keeps_unknown_reservation_and_quota(
    tmp_path: Path,
) -> None:
    class ResetTransport(FakeTransport):
        def create_issue(self, repo: str, title: str, body: str) -> dict[str, int]:
            self.calls.append(("create", repo, title, body))
            raise TimeoutError("connection reset after write")

    transport = ResetTransport()
    service = _service(tmp_path, transport, mode="publish", daily_limit=1)
    first = service.report("lead", "Friction 0", "Generic report 0.")
    second = service.report("lead", "Friction 1", "Generic report 1.")
    assert first["status"] == "outcome_unknown"
    assert second["status"] == "rate_limited"
    assert len([call for call in transport.calls if call[0] == "create"]) == 1


def test_container_mode_rejects_loopback_listen_host(tmp_path: Path) -> None:
    raw = _host_dict(tmp_path)
    raw["hermes"]["runtime"] = "container"
    raw["hermes"]["listen_host"] = "127.0.0.1"
    raw["feedback"] = _feedback(tmp_path, listen_host="127.0.0.1")
    path = tmp_path / "host-container-loopback.yml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="private non-loopback"):
        config.load(path)


def test_container_mode_rejects_loopback_override_with_private_hermes_host(
    tmp_path: Path,
) -> None:
    raw = _host_dict(tmp_path)
    raw["hermes"]["runtime"] = "container"
    raw["hermes"]["listen_host"] = "172.17.0.1"
    raw["feedback"] = _feedback(tmp_path, listen_host="127.0.0.1")
    path = tmp_path / "host-container-override.yml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="private non-loopback"):
        config.load(path)
