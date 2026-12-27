from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any
from urllib.error import URLError

import pytest

from skills.field_feedback import field_feedback
from tests.test_field_feedback import ROOT, FakeTransport, values_for


def cli_arguments(values: Path, company: Path) -> list[str]:
    return [
        "--form",
        str(ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"),
        "--values",
        str(values),
        "--company-data",
        str(company),
        "--repo",
        "synthetic/repo",
        "--title",
        "Synthetic field bug",
    ]


def write_cli_inputs(
    tmp_path: Path, values: dict[str, str], company: dict[str, Any]
) -> tuple[Path, Path]:
    values_path = tmp_path / "values.json"
    company_path = tmp_path / "company.json"
    values_path.write_text(json.dumps(values), encoding="utf-8")
    company_path.write_text(json.dumps(company), encoding="utf-8")
    return values_path, company_path


class UnknownTransport:
    def create_issue(self, repo: str, title: str, body: str) -> dict[str, Any]:
        raise field_feedback.DeliveryOutcomeUnknown("synthetic timeout")


def test_cli_reports_unknown_delivery_outcome(tmp_path: Path) -> None:
    fields = field_feedback.load_form(
        ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"
    )
    values_path, company_path = write_cli_inputs(tmp_path, values_for(fields), {})
    output: list[str] = []
    result = field_feedback.run_cli(
        cli_arguments(values_path, company_path),
        input_func=lambda _prompt: "CONFIRM",
        output=output.append,
        transport=UnknownTransport(),
        scanner=lambda _text: field_feedback.ScanResult(),
    )
    assert result == 5
    assert output[-1] == "Outcome unknown: check the repository before retrying."


def test_github_transport_timeout_is_outcome_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = field_feedback.GitHubIssueTransport("synthetic-token")

    def timeout(_request: Any, timeout: float) -> Any:
        raise URLError("synthetic timeout")

    monkeypatch.setattr(transport.opener, "open", timeout)
    with pytest.raises(field_feedback.DeliveryOutcomeUnknown):
        transport.create_issue("synthetic/repo", "Synthetic title", "Synthetic body")


@pytest.mark.parametrize("raw", [b"not json", b"[]", b'{"number": "123"}'])
def test_github_transport_unreadable_success_is_outcome_unknown(
    monkeypatch: pytest.MonkeyPatch, raw: bytes
) -> None:
    transport = field_feedback.GitHubIssueTransport("synthetic-token")

    class Response:
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def getcode(self) -> int:
            return 201

        def read(self) -> bytes:
            return raw

    monkeypatch.setattr(transport.opener, "open", lambda *_args, **_kwargs: Response())
    with pytest.raises(field_feedback.DeliveryOutcomeUnknown):
        transport.create_issue("synthetic/repo", "Synthetic title", "Synthetic body")


def test_cli_prints_safe_category_and_line(tmp_path: Path) -> None:
    fields = field_feedback.load_form(
        ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"
    )
    values = values_for(fields)
    values["symptom"] = "Host: db.synthetic.internal"
    values_path, company_path = write_cli_inputs(
        tmp_path, values, {"hostnames": ["db.synthetic.internal"]}
    )
    output: list[str] = []
    result = field_feedback.run_cli(
        cli_arguments(values_path, company_path),
        input_func=lambda _prompt: pytest.fail("confirmation must not be requested"),
        output=output.append,
        transport=FakeTransport(),
        scanner=lambda _text: field_feedback.ScanResult(),
    )
    assert result == 2
    assert any("hostname" in line and "line " in line for line in output)
    assert all("db.synthetic.internal" not in line for line in output)


def test_cli_accepts_realistic_versions_and_ordinary_prose(tmp_path: Path) -> None:
    fields = field_feedback.load_form(
        ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"
    )
    values = values_for(fields)
    values["campo_adapter_version"] = (
        "campo=0.4.2; adapter=1.2.3; Python 3.12; UTF-8; e.g.; and/or"
    )
    values_path, company_path = write_cli_inputs(tmp_path, values, {})
    result = field_feedback.run_cli(
        [*cli_arguments(values_path, company_path), "--prepare-only"],
        input_func=lambda _prompt: pytest.fail("prepare-only must not confirm"),
        output=lambda _text: None,
        scanner=lambda _text: field_feedback.ScanResult(),
    )
    assert result == 0


def test_cli_refuses_ipv6_after_a_log_label(tmp_path: Path) -> None:
    fields = field_feedback.load_form(
        ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"
    )
    values = values_for(fields)
    values["symptom"] = "inet6 addr:2001:db8:12::7/64"
    values_path, company_path = write_cli_inputs(tmp_path, values, {})
    output: list[str] = []
    result = field_feedback.run_cli(
        [*cli_arguments(values_path, company_path), "--prepare-only"],
        input_func=lambda _prompt: pytest.fail("prepare-only must not confirm"),
        output=output.append,
        transport=FakeTransport(),
        scanner=lambda _text: field_feedback.ScanResult(),
    )
    assert result == 2
    assert any("address" in line for line in output)


def varied_planted_token() -> str:
    # Assemble the synthetic token at run time so the source is not a live credential.
    return "gh" + "p_" + "aB3xY9qZ7mN2pL5sT8vC4dF6gH1jK0QwErTy"


def test_scanner_environment_excludes_repository_and_config_overrides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "other-repository"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "other-index"))
    monkeypatch.setenv("GITLEAKS_CONFIG", str(tmp_path / "permissive.toml"))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    result = field_feedback.run_gitleaks("Synthetic field bug")
    assert result.clean
    assert len(calls) == 3
    for _command, kwargs in calls:
        environment = kwargs["env"]
        assert "GIT_DIR" not in environment
        assert "GIT_INDEX_FILE" not in environment
        assert "GITLEAKS_CONFIG" not in environment
        assert environment["PATH"] == "/usr/bin:/bin"


@pytest.mark.skipif(
    shutil.which("gitleaks") is None, reason="pinned gitleaks is not installed"
)
def test_gitleaks_accepts_a_clean_report() -> None:
    result = field_feedback.run_gitleaks(
        "Synthetic field bug\n\nNo credentials or deployment data."
    )
    assert result.clean


@pytest.mark.skipif(
    shutil.which("gitleaks") is None, reason="pinned gitleaks is not installed"
)
def test_gitleaks_catches_a_varied_planted_secret() -> None:
    result = field_feedback.run_gitleaks("token = '" + varied_planted_token() + "'")
    assert not result.clean


@pytest.mark.skipif(
    shutil.which("gitleaks") is None, reason="pinned gitleaks is not installed"
)
def test_gitleaks_inline_allow_does_not_disable_scanning() -> None:
    result = field_feedback.run_gitleaks(
        "token = '" + varied_planted_token() + "'  # gitleaks:allow"
    )
    assert not result.clean


def test_cli_displays_non_default_api_url_before_confirmation(tmp_path: Path) -> None:
    fields = field_feedback.load_form(
        ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"
    )
    values_path, company_path = write_cli_inputs(tmp_path, values_for(fields), {})
    output: list[str] = []
    prompts: list[str] = []

    def fake_input(prompt: str) -> str:
        prompts.append(prompt)
        return "NO"

    result = field_feedback.run_cli(
        [
            *cli_arguments(values_path, company_path),
            "--api-url",
            "http://127.0.0.1:19999",
        ],
        input_func=fake_input,
        output=output.append,
        scanner=lambda _text: field_feedback.ScanResult(),
    )
    assert result == 3
    assert "API URL: http://127.0.0.1:19999" in output
    assert prompts


def test_cli_rejects_disallowed_api_url_before_confirmation(tmp_path: Path) -> None:
    fields = field_feedback.load_form(
        ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"
    )
    values_path, company_path = write_cli_inputs(tmp_path, values_for(fields), {})
    output: list[str] = []
    asked = False

    def fake_input(_prompt: str) -> str:
        nonlocal asked
        asked = True
        return "CONFIRM"

    result = field_feedback.run_cli(
        [
            *cli_arguments(values_path, company_path),
            "--api-url",
            "https://evil.example",
        ],
        input_func=fake_input,
        output=output.append,
        scanner=lambda _text: field_feedback.ScanResult(),
    )
    assert result == 2
    assert not asked


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://evil.example",
        "https://api.github.com.evil.example",
        "http://api.github.com",
        "https://api.github.com:8443",
        "http://127.0.0.1:99999",
        "http://127.0.0.1:abc",
        "https://api.github.com/custom",
        "https://api.github.com?x=1",
        "https://user:pass@api.github.com",
    ],
)
def test_github_transport_rejects_non_github_and_malformed_api_urls(
    bad_url: str,
) -> None:
    with pytest.raises(ValueError, match="invalid GitHub API URL"):
        field_feedback.GitHubIssueTransport("synthetic-token", api_url=bad_url)


def test_github_transport_accepts_default_and_loopback_urls() -> None:
    assert (
        field_feedback.GitHubIssueTransport("synthetic-token").api_url
        == "https://api.github.com"
    )
    assert (
        field_feedback.GitHubIssueTransport(
            "synthetic-token", api_url="https://api.github.com:443/"
        ).api_url
        == "https://api.github.com:443"
    )
    assert (
        field_feedback.GitHubIssueTransport(
            "synthetic-token", api_url="http://127.0.0.1:18080/"
        ).api_url
        == "http://127.0.0.1:18080"
    )


def test_github_transport_refuses_redirect_without_forwarding_token() -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen_paths: list[str] = []
    target_url: list[str] = []

    class RedirectHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            seen_paths.append(self.path)
            if self.path == "/redirected":
                self.send_response(201)
                self.end_headers()
                self.wfile.write(b'{"number": 999}')
                return
            self.send_response(302)
            self.send_header("Location", target_url[0])
            self.end_headers()

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    target_url.append(f"http://127.0.0.1:{server.server_port}/redirected")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        transport = field_feedback.GitHubIssueTransport(
            "synthetic-token", api_url=f"http://127.0.0.1:{server.server_port}"
        )
        with pytest.raises(field_feedback.DeliveryOutcomeUnknown):
            transport.create_issue("synthetic/repo", "Title", "Body")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert seen_paths == ["/repos/synthetic/repo/issues"]


@pytest.mark.parametrize(
    "url",
    [
        "https://user:pass@localhost/api",
        "http://token@127.0.0.1:8080/v1",
        "https://user:secret@github.com/org/repo",
        "postgres://admin:secret@localhost:5432/app",
    ],
)
def test_credential_bearing_url_on_allowlisted_host_is_a_secret_finding(
    url: str,
) -> None:
    result = field_feedback.scan_company_data(
        f"Endpoint: {url}", field_feedback.CompanyData()
    )
    assert not result.clean
    assert any(finding.category == "secret" for finding in result.findings)
