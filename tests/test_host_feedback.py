"""Synthetic tests for the host-only platform feedback bridge."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import stat
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.host import config, render
from control_plane.host.feedback.config import FeedbackRuntimeConfig
from control_plane.host.feedback.http import FeedbackHTTPServer
from control_plane.host.feedback.security import FeedbackError, OpenIssue, read_token
from control_plane.host.feedback.service import FeedbackService
from control_plane.host.feedback.tenants import TenantDenylist
from control_plane.host.hermes_units import hermes_profile_config
from skills.field_feedback import field_feedback as field_scanner

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_TEXT = "synthetic-value"


def _host_dict(
    tmp_path: Path, *, runtime: str = "host", listen_host: str = "127.0.0.1"
) -> dict[str, Any]:
    return {
        "name": "dev-vm",
        "state_dir": str(tmp_path / "state"),
        "models": {"m": {"provider": "openai-codex", "name": "synthetic-model"}},
        "default_model": "m",
        "paperclip": {"port": 3100, "public_url": "http://127.0.0.1:3100"},
        "hermes": {
            "runtime": runtime,
            "listen_host": listen_host,
            "executable": "hermes",
            "profiles": [
                {
                    "id": "lead",
                    "name": "Lead Engineer",
                    "role": "lead",
                    "port": 8642,
                    "model": "m",
                },
                {
                    "id": "reviewer",
                    "name": "Reviewer",
                    "role": "reviewer",
                    "port": 8643,
                    "model": "m",
                },
            ],
        },
    }


def _write_host(tmp_path: Path, feedback: dict[str, Any] | None, **kwargs: Any) -> Path:
    raw = _host_dict(tmp_path, **kwargs)
    if feedback is not None:
        raw["feedback"] = feedback
    path = tmp_path / "host.yml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return path


def _feedback(tmp_path: Path, **overrides: Any) -> dict[str, Any]:
    token = tmp_path / "github.token"
    token.write_text(FIXTURE_TEXT + "\n", encoding="utf-8")
    os.chmod(token, 0o600)
    value: dict[str, Any] = {
        "repository": "synthetic/repo",
        "token_file": str(token),
        "mode": "review",
        "profiles": ["lead"],
    }
    value.update(overrides)
    return value


def _runtime(
    tmp_path: Path, mode: str = "review", daily_limit: int = 4
) -> FeedbackRuntimeConfig:
    tmp_path.mkdir(parents=True, exist_ok=True)
    token = tmp_path / "token"
    token.write_text(FIXTURE_TEXT + "\n", encoding="utf-8")
    os.chmod(token, 0o600)
    return FeedbackRuntimeConfig(
        repository="synthetic/repo",
        token_file=token,
        mode=mode,
        api_url="https://api.github.com",
        daily_limit=daily_limit,
        listen_host="127.0.0.1",
        port=8765,
        allowed_profiles={"lead": "lead"},
        denylist=TenantDenylist(
            names=("Private Tenant",), hostnames=("db.synthetic.internal",)
        ),
        state_dir=tmp_path / "feedback-state",
        capability_hashes={"lead": hashlib.sha256(b"synthetic-capability").hexdigest()},
    )


def _service(
    tmp_path: Path,
    transport: Any,
    *,
    mode: str = "review",
    daily_limit: int = 4,
) -> FeedbackService:
    return FeedbackService(
        _runtime(tmp_path, mode, daily_limit),
        scanner=lambda _text: field_scanner.ScanResult(),
        transport_factory=lambda: transport,
        clock=lambda: datetime(2026, 1, 1, tzinfo=UTC),
    )


class FakeTransport:
    def __init__(self, open_issues: list[OpenIssue] | None = None) -> None:
        self.open_issues = open_issues or []
        self.calls: list[tuple[Any, ...]] = []

    def list_open_issues(self, repo: str) -> list[OpenIssue]:
        self.calls.append(("list", repo))
        return self.open_issues

    def create_issue(self, repo: str, title: str, body: str) -> dict[str, int]:
        self.calls.append(("create", repo, title, body))
        return {"number": 42}


def test_feedback_is_disabled_by_default(tmp_path: Path) -> None:
    loaded = config.load(_write_host(tmp_path, None))
    assert not loaded.feedback.enabled


def test_render_is_profile_scoped_and_never_contains_token(tmp_path: Path) -> None:
    loaded = config.load(_write_host(tmp_path, _feedback(tmp_path)))
    rendered = render.render_all(
        loaded, systemd_dir=tmp_path / "systemd", repo_root=ROOT
    )
    lead = yaml.safe_load(
        (loaded.state_dir / "hermes" / "lead" / "config.yaml").read_text()
    )
    reviewer = yaml.safe_load(
        (loaded.state_dir / "hermes" / "reviewer" / "config.yaml").read_text()
    )
    entry = lead["mcp_servers"]["feedback"]
    assert entry["url"] == "http://127.0.0.1:8765/mcp/lead"
    assert entry["tools"]["include"] == ["report_platform_issue"]
    assert entry["headers"] == {"Authorization": "Bearer ${CAMPO_FEEDBACK_CAPABILITY}"}
    assert "feedback" not in reviewer.get("mcp_servers", {})
    manifest = Path(rendered["feedback_runtime"])
    assert stat.S_IMODE(manifest.stat().st_mode) == 0o600
    manifest_text = manifest.read_text(encoding="utf-8")
    assert FIXTURE_TEXT not in manifest_text
    gateway_text = (loaded.state_dir / "hermes" / "lead" / "gateway.env").read_text()
    capability = next(
        line.split("=", 1)[1]
        for line in gateway_text.splitlines()
        if line.startswith("CAMPO_FEEDBACK_CAPABILITY=")
    )
    assert capability not in manifest_text
    assert hashlib.sha256(capability.encode()).hexdigest() in manifest_text
    runtime = FeedbackRuntimeConfig.from_manifest(manifest)
    assert set(runtime.capability_hashes) == {"lead"}
    assert runtime.token_file == loaded.feedback.token_file
    assert FIXTURE_TEXT not in json.dumps(lead)
    assert rendered["feedback_units"] == ["campo-feedback-dev-vm.service"]
    unit = tmp_path / "systemd" / "campo-feedback-dev-vm.service"
    assert "control_plane.host.feedback serve --runtime" in unit.read_text()
    assert (tmp_path / "systemd" / rendered["feedback_units"][0]).is_file()


def test_container_feedback_uses_host_gateway_without_credentials(
    tmp_path: Path,
) -> None:
    loaded = config.load(
        _write_host(
            tmp_path,
            _feedback(tmp_path),
            runtime="container",
            listen_host="172.17.0.1",
        )
    )
    profile = loaded.hermes.profiles[0]
    rendered = hermes_profile_config(profile, profile_dir=tmp_path, config=loaded)
    entry = rendered["mcp_servers"]["feedback"]
    assert entry["url"] == "http://host.docker.internal:8765/mcp/lead"
    assert entry["headers"] == {"Authorization": "Bearer ${CAMPO_FEEDBACK_CAPABILITY}"}
    assert "env" not in entry
    assert FIXTURE_TEXT not in json.dumps(rendered)


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"mode": "automatic"}, "review or publish"),
        ({"daily_limit": 0}, "between 1 and 20"),
        ({"port": 8642}, "collides"),
        ({"token_env": "GITHUB_TOKEN"}, "unknown keys"),
        ({"api_url": "https://api.example.com"}, "GitHub API URL"),
        ({"profiles": ["nobody"]}, "at least one configured profile"),
    ],
)
def test_invalid_feedback_config_fails_closed(
    tmp_path: Path, change: dict[str, Any], match: str
) -> None:
    feedback = _feedback(tmp_path, **change)
    with pytest.raises(ValueError, match=match):
        config.load(_write_host(tmp_path, feedback))


def test_scan_findings_do_not_disclose_private_values() -> None:
    scan = field_scanner.scan_company_data(
        "Private Tenant at db.synthetic.internal",
        field_scanner.CompanyData(
            names=("Private Tenant",), hostnames=("db.synthetic.internal",)
        ),
    )
    assert not scan.clean
    assert "Private Tenant" not in repr(scan)
    assert "db.synthetic.internal" not in repr(scan)


def test_review_mode_queues_without_transport(tmp_path: Path) -> None:
    class NoTransport:
        def list_open_issues(self, _repo: str) -> list[OpenIssue]:
            raise AssertionError("review mode must not read GitHub")

        def create_issue(self, *_args: Any) -> dict[str, int]:
            raise AssertionError("review mode must not write GitHub")

    service = _service(tmp_path, NoTransport())
    result = service.report("lead", "Platform friction", "The bridge times out.")
    assert result["status"] == "queued"
    assert service.queued_reviews() == [result["review_id"]]
    review_path = service.store.review_dir / f"{result['review_id']}.json"
    assert stat.S_IMODE(review_path.stat().st_mode) == 0o600


def test_review_publication_requires_confirmation_and_dedupes(tmp_path: Path) -> None:
    transport = FakeTransport()
    service = _service(tmp_path, transport)
    queued = service.report("lead", "Platform friction", "The bridge times out.")
    assert (
        service.publish_review(queued["review_id"])["status"] == "confirmation_required"
    )
    assert transport.calls == []
    assert service.publish_review(queued["review_id"], confirmed=True) == {
        "status": "published",
        "issue_number": 42,
    }
    assert [call[0] for call in transport.calls] == ["list", "create"]
    assert service.queued_reviews() == []
    duplicate = service.report("lead", "Platform friction", "The bridge times out.")
    assert duplicate["status"] == "duplicate"
    assert len(transport.calls) == 2


def test_publish_mode_checks_open_issues_and_daily_limit(tmp_path: Path) -> None:
    existing = OpenIssue(7, "Platform friction", "The bridge times out.")
    transport = FakeTransport([existing])
    service = _service(tmp_path, transport, mode="publish")
    duplicate = service.report("lead", "Platform friction", "The bridge times out.")
    assert duplicate["reason"] == "open_issue"
    assert [call[0] for call in transport.calls] == ["list"]

    other = FakeTransport()
    limited = _service(tmp_path / "limited", other, mode="publish", daily_limit=1)
    assert (
        limited.report("lead", "First friction", "First generic report.")["status"]
        == "published"
    )
    assert (
        limited.report("lead", "Second friction", "Second generic report.")["status"]
        == "rate_limited"
    )
    assert [call[0] for call in other.calls].count("create") == 1


def test_unknown_outcome_closes_review_and_blocks_retry(tmp_path: Path) -> None:
    class UnknownTransport(FakeTransport):
        def create_issue(self, *_args: Any) -> dict[str, int]:
            raise field_scanner.DeliveryOutcomeUnknown("synthetic timeout")

    service = _service(tmp_path, UnknownTransport())
    queued = service.report("lead", "Platform friction", "The bridge times out.")
    result = service.publish_review(queued["review_id"], confirmed=True)
    assert result["status"] == "outcome_unknown"
    with pytest.raises(FeedbackError):
        service.read_review(queued["review_id"])
    assert (
        service.report("lead", "Platform friction", "The bridge times out.")["status"]
        == "duplicate"
    )


def test_token_file_requires_exact_permissions(tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text(FIXTURE_TEXT + "\n", encoding="utf-8")
    os.chmod(token, 0o644)
    with pytest.raises(FeedbackError):
        read_token(token)
    os.chmod(token, 0o600)
    assert read_token(token) == FIXTURE_TEXT


def test_token_file_rejects_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_text(FIXTURE_TEXT + "\n", encoding="utf-8")
    os.chmod(target, 0o600)
    link = tmp_path / "token"
    link.symlink_to(target)
    with pytest.raises(FeedbackError):
        read_token(link)


def test_mcp_endpoint_advertises_only_narrow_tool(tmp_path: Path) -> None:
    service = _service(tmp_path, FakeTransport())
    server = FeedbackHTTPServer("127.0.0.1", 0, service)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection(
            "127.0.0.1", server.server_port, timeout=5
        )
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/list",
            "params": {},
        }
        connection.request(
            "POST",
            "/mcp/lead",
            body=json.dumps(payload),
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        assert response.status == 401
        assert json.loads(response.read())["error"] == "authentication_required"
        connection.request(
            "POST",
            "/mcp/lead",
            body=json.dumps(payload),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer synthetic-capability",
            },
        )
        response = connection.getresponse()
        body = json.loads(response.read())
        assert response.status == 200
        tools = body["result"]["tools"]
        assert [tool["name"] for tool in tools] == ["report_platform_issue"]
        assert tools[0]["inputSchema"]["additionalProperties"] is False
        call = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "report_platform_issue",
                "arguments": {
                    "title": "Platform friction",
                    "body": "The bridge times out.",
                },
            },
        }
        connection.request(
            "POST",
            "/mcp/lead",
            body=json.dumps(call),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer synthetic-capability",
            },
        )
        response = connection.getresponse()
        result = json.loads(response.read())["result"]["structuredContent"]
        assert response.status == 200
        assert result["status"] == "queued"
        connection.request("GET", "/mcp")
        response = connection.getresponse()
        assert response.status == 405
        assert response.getheader("Allow") == "POST"
        response.read()
        connection.request("GET", "/mcp/lead")
        response = connection.getresponse()
        assert response.status == 405
        assert response.getheader("Allow") == "POST"
        response.read()
        for offered, expected in (
            ("2025-11-25", "2025-11-25"),
            ("2025-03-26", "2025-03-26"),
            ("2024-11-05", "2024-11-05"),
            ("1999-01-01", "2025-11-25"),
        ):
            init = {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "initialize",
                "params": {"protocolVersion": offered},
            }
            connection.request(
                "POST",
                "/mcp/lead",
                body=json.dumps(init),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer synthetic-capability",
                },
            )
            response = connection.getresponse()
            assert response.status == 200
            assert json.loads(response.read())["result"]["protocolVersion"] == expected
        connection.request(
            "POST",
            "/mcp/reviewer",
            body=json.dumps(payload),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer synthetic-capability",
            },
        )
        response = connection.getresponse()
        assert response.status == 401
        response.read()
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
