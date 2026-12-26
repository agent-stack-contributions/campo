"""Executable Wave 1 checks for Hermes tool-output secret redaction and docs."""

from __future__ import annotations

import logging
import sys
import types
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
HERMES_IMAGE = ROOT / "components/agent-runtime/hermes/image"
PATCH_NAME = "hermes-tool-output-secret-redaction.patch"


def _extract_added_file(patch_text: str, rel_path: str) -> str:
    """Extract the full contents of a newly added file from a unified diff."""
    marker = f"diff --git a/{rel_path} b/{rel_path}\n"
    start = patch_text.index(marker)
    next_diff = patch_text.find("\ndiff --git ", start + len(marker))
    section = patch_text[start:] if next_diff == -1 else patch_text[start:next_diff]
    lines: list[str] = []
    in_hunk = False
    for line in section.splitlines():
        if line.startswith("@@ "):
            in_hunk = True
            continue
        if in_hunk and line.startswith("+"):
            lines.append(line[1:])
    assert lines, f"No added lines found for {rel_path}"
    return "\n".join(lines) + "\n"


def _load_code_literals_module() -> Any:
    """Compile and return the patched ``agent/redact_code_literals.py`` module."""
    patch = (HERMES_IMAGE / PATCH_NAME).read_text(encoding="utf-8")
    source = _extract_added_file(patch, "agent/redact_code_literals.py")
    mod = types.ModuleType("hermes_redact_code_literals_under_test")
    exec(compile(source, "agent/redact_code_literals.py", "exec"), mod.__dict__)  # noqa: S102 -- executing repo patch module
    return mod


def test_hermes_redaction_patch_registered_for_both_variants() -> None:
    series = (HERMES_IMAGE / "series").read_text(encoding="utf-8")
    assert f"{PATCH_NAME} baseline managed" in series
    assert (HERMES_IMAGE / PATCH_NAME).is_file()


def test_hermes_redaction_patch_stays_inside_agent_overlay_and_drops_dead_code() -> (
    None
):
    patch = (HERMES_IMAGE / PATCH_NAME).read_text(encoding="utf-8")
    targets = [
        line.removeprefix("+++ b/").strip()
        for line in patch.splitlines()
        if line.startswith("+++ b/")
    ]
    assert targets == ["agent/redact.py", "agent/redact_code_literals.py"]
    assert "StreamingSecretRedactor" not in patch
    assert "redact_with_audit" not in patch
    assert "mask_nonreusable" not in _extract_added_file(
        patch, "agent/redact_code_literals.py"
    )
    assert "tool_output_secret_redacted category=%s source=%s count=%d" in patch
    assert 'source="terminal"' in patch
    assert 'source="egress"' in patch
    assert 'source="execute_code"' in patch
    assert "_emit_audit=False" in patch


def test_code_literals_redacts_quoted_complex_and_escaped_secrets() -> None:
    mod = _load_code_literals_module()
    redact = mod.redact_code_literal_secrets_with_counts

    conn = "DefaultEndpointsProtocol=https;AccountName=acct;AccountKey=AAAA1111bbbb2222==,extra"
    text = f'connection_string = "{conn}"'
    out, counts = redact(text)
    assert out == 'connection_string = "«redacted:connection_string»"'
    assert counts == {"connection_string": 1}

    pw = r"p@ss;word,{1}\"quote\"99"
    out, counts = redact(f'password = "{pw}"')
    assert out == 'password = "«redacted:credential»"'
    assert counts == {"credential": 1}

    pem = r"-----BEGIN PRIVATE KEY-----\nMIIEvgIBADANBgkq\n-----END PRIVATE KEY-----\n"
    out, counts = redact(f'{{"private_key": "{pem}"}}')
    assert out == '{"private_key": "«redacted:private_key»"}'
    assert counts == {"private_key": 1}

    # Single-quoted complex password.
    out, counts = redact("api_secret = 'Abc;123,{xyz}\\!@#9'")
    assert out == "api_secret = '«redacted:api_key»'"
    assert counts == {"api_key": 1}


def test_code_literals_redacts_unquoted_sas_and_connection_strings() -> None:
    mod = _load_code_literals_module()
    redact = mod.redact_code_literal_secrets_with_counts

    sas = "sv=2024-05-01&ss=bfqt&srt=sco&sp=rwdlac&sig=ABCDEF1234567890xyz%3D"
    out, counts = redact(f"sas_token={sas}")
    assert out == "sas_token=«redacted:credential»"
    assert "ABCDEF1234567890" not in out
    assert counts == {"credential": 1}

    conn = "Server=db.local;Database=app;Password=Str0ng!Pass;Encrypt=true"
    out, counts = redact(f"connection_string={conn};")
    # Internal semicolons stay part of the value; trailing statement ';' survives.
    assert out == "connection_string=«redacted:connection_string»;"
    assert "Str0ng!Pass" not in out
    assert counts == {"connection_string": 1}


def test_code_literals_urls_calls_paths_and_placeholders() -> None:
    mod = _load_code_literals_module()
    redact = mod.redact_code_literal_secrets_with_counts

    # Non-secret URLs, filesystem paths, calls, subscripts, dotted attrs, and placeholders stay intact.
    safe_lines = [
        'api_key = "https://example.com/docs/auth?v=2"',
        'private_key = "/etc/ssl/certs/public-bundle.pem"',
        "password = client.getSecret(name)",
        "api_key = cfg.secrets[0]",
        "api_key = self.config.apiKey",
        'password = "<your-password-here>"',
        'access_token = "example_token_123456"',
        "password = os.getenv('DB_PASS')",
        'password = "expired"',
        'api_key = "changeme-123456"',
    ]
    for line in safe_lines:
        out, counts = redact(line)
        assert out == line, f"unexpectedly redacted safe line: {line!r} -> {out!r}"
        assert counts == {}

    # Credentialed HTTP(S) URLs must be redacted.
    url_auth = 'connection_string = "https://svcuser:S3cr3tPass!@db.example.com/api"'
    out, counts = redact(url_auth)
    assert "S3cr3tPass!" not in out
    assert counts == {"connection_string": 1}

    url_sig = (
        'sas_token = "https://acct.blob.core.windows.net/c/f?sv=2024&sig=REAL999xyz==" '
    )
    out, counts = redact(url_sig)
    assert "REAL999xyz" not in out
    assert counts == {"credential": 1}


def test_code_literals_preserves_json_headers_apikey_but_redacts_standalone() -> None:
    mod = _load_code_literals_module()
    redact = mod.redact_code_literal_secrets_with_counts

    header_payload = (
        '{"headers": {"apikey": "abcd=\\"opaque-session-secret-1234567890\\"; Path=/"}, '
        '"model": "example"}'
    )
    out, counts = redact(header_payload)
    assert out == header_payload
    assert counts == {}

    standalone = '{"apikey": "opaque-prod-value-9876543210"}'
    out, counts = redact(standalone)
    assert out == '{"apikey": "«redacted:api_key»"}'
    assert counts == {"api_key": 1}


def test_audit_warning_format_and_secret_absence(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import threading

    patch = (HERMES_IMAGE / PATCH_NAME).read_text(encoding="utf-8")
    # Extract the exact _emit_redaction_audit helper added to agent/redact.py.
    added_lines = [
        line[1:]
        for line in patch.split("diff --git a/agent/redact_code_literals.py")[
            0
        ].splitlines()
        if line.startswith("+") and not line.startswith("+++")
    ]
    added_src = "\n".join(added_lines)
    start = added_src.index("def _emit_redaction_audit(")
    end = added_src.index("\n\ndef ", start)
    audit_src = added_src[start:end]

    ns: dict[str, Any] = {
        "_audit_guard": threading.local(),
        "logger": logging.getLogger("test_hermes_audit"),
    }
    exec(compile(audit_src, "agent/redact.py::_emit_redaction_audit", "exec"), ns)  # noqa: S102 -- executing repo patch helper
    emit = ns["_emit_redaction_audit"]

    mod = _load_code_literals_module()
    secret = "UltraS3cr3t!" + "Value#42"
    out, counts = mod.redact_code_literal_secrets_with_counts(
        f'api_key = "{secret}"\npassword = "{secret}"'
    )
    assert secret not in out
    assert counts == {"api_key": 1, "credential": 1}

    with caplog.at_level(logging.WARNING, logger="test_hermes_audit"):
        emit("terminal", counts)
        emit("terminal", {})
    assert len(caplog.records) == 1
    msg = caplog.records[0].getMessage()
    assert (
        msg
        == "tool_output_secret_redacted category=api_key,credential source=terminal count=2"
    )
    assert secret not in msg
    assert sys.version_info >= (3, 10)


def test_architecture_docs_cover_redaction_boundaries() -> None:
    doc = (ROOT / "docs/architecture.md").read_text(encoding="utf-8")
    assert "## Tool-output secret redaction" in doc
    assert "read_file" in doc
    assert "search_files" in doc
    assert "terminal" in doc
    assert "execute_code" in doc
    assert "redact_code_output" in doc
    assert "file_read" in doc
    assert "codex_local" in doc
    assert "claude_local" in doc
    assert "diagnostic `repr` masking" in doc
    assert "one per modified pattern pass" in doc
    assert "can't intercept those tool outputs" in doc
    assert "code-literal matches and `file_read` token" in doc
    assert "keep upstream ellipsis or star masks" in doc


def test_code_literals_placeholder_anchors_and_jwk_not_exempt() -> None:
    mod = _load_code_literals_module()
    redact = mod.redact_code_literal_secrets_with_counts

    # Valid full-value placeholders stay intact.
    for safe in [
        'password = "<your-password-here>"',
        'api_key = "${API_KEY}"',
        'api_key = "{api_key}"',
        'api_key = "$ENV{API_KEY}"',
        'password = os.getenv("DB_PASS")',
    ]:
        out, counts = redact(safe)
        assert out == safe, f"unexpectedly redacted safe placeholder: {safe!r}"
        assert counts == {}

    # Secrets merely starting with placeholder syntax or JSON/JWK objects must be redacted.
    for leaky in [
        'password = "<tag>RealS3cr3t!1"',
        'api_key = "${var}RealS3cr3t!1"',
        'api_key = "{prefix}RealS3cr3t!1"',
        'private_key = \'{"kty":"RSA","d":"SuperSecretPrivateKeyExponent123"}\'',
    ]:
        out, counts = redact(leaky)
        assert "RealS3cr3t" not in out, leaky
        assert "SuperSecretPrivateKeyExponent123" not in out, leaky
        assert sum(counts.values()) == 1, (leaky, counts)


def test_terminal_diagnostic_repr_audit_wiring() -> None:
    patch = (HERMES_IMAGE / PATCH_NAME).read_text(encoding="utf-8")
    assert "_extra_audit_counts" in patch
    assert 'extra_audit = {"diagnostic_repr": 1}' in patch


def test_code_literals_strict_json_headers_exemption() -> None:
    mod = _load_code_literals_module()
    redact = mod.redact_code_literal_secrets_with_counts

    # Unclosed multi-line, truncated same-line, and sibling top-level apikey must be redacted.
    for leaky in [
        '"headers": {\n  "x": 1\napikey = "RealSecretValue12345!"',
        '"headers": {"x": 1, "apikey": "RealSecretValue12345!"',
        '{"headers": {"x": "1"}, "apikey": "RealSecretValue12345!"}',
    ]:
        out, counts = redact(leaky)
        assert "RealSecretValue12345!" not in out, leaky
        assert counts == {"api_key": 1}, (leaky, counts)

    # Complete single-line JSON fixture with apikey inside "headers" stays intact.
    header_payload = (
        '{"headers": {"apikey": "abcd=\\"opaque-session-secret-1234567890\\"; Path=/"}, '
        '"model": "example"}'
    )
    out, counts = redact(header_payload)
    assert out == header_payload
    assert counts == {}


def test_egress_and_code_output_combined_post_pass_audit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import re
    import threading

    patch = (HERMES_IMAGE / PATCH_NAME).read_text(encoding="utf-8")
    assert 'audit_counts["bearer_token"]' in patch
    assert 'audit_counts["env_dump"]' in patch
    assert "_audit_counts_out=audit_counts" in patch

    # Execute the exact patched _emit_redaction_audit, _merge_category_counts,
    # redact_for_egress, and redact_code_output bodies (added + context lines).
    patched_lines = [
        line[1:]
        for line in patch.split("diff --git a/agent/redact_code_literals.py")[
            0
        ].splitlines()
        if line.startswith(("+", " ")) and not line.startswith("+++")
    ]
    patched_src = "\n".join(patched_lines)
    a_start = patched_src.index("def _emit_redaction_audit(")
    a_end = patched_src.index("\n\ndef redact_sensitive_text(", a_start)
    e_start = patched_src.index('    text = str(text or "")\n    audit_counts')
    e_end = patched_src.index("\n    return text\n", e_start) + len(
        "\n    return text\n"
    )
    egress_src = (
        "def redact_for_egress(text, urls=False, keep_phone_numbers=False):\n"
        + patched_src[e_start:e_end]
    )
    c_start = patched_src.index("def redact_code_output(")
    c_end = patched_src.index("\n    return after_env", c_start) + len(
        "\n    return after_env"
    )

    ns: dict[str, Any] = {
        "_audit_guard": threading.local(),
        "logger": logging.getLogger("test_hermes_postpass"),
        "REDACTION_UNAVAILABLE": "[redaction-unavailable]",
        "_BEARER_RESIDUE_RE": re.compile(
            r"(?<![A-Za-z0-9_])Bearer\s+(?:\[[^\]]+\]|[A-Za-z0-9._~+/-]{20,}=*)",
            re.IGNORECASE,
        ),
        "_ENV_DUMP_LINE_RE": re.compile(r"^([A-Z][A-Z0-9_]*)=(\S.*)$", re.MULTILINE),
        "_redact_enabled": lambda: True,
        "_assignment_sub": lambda fn, check_keyword=True: fn,
        "_mask_token": lambda v: "***",
        "_mask_env_dump_line": lambda m, _fn: f"{m.group(1)}=***",
    }
    exec(  # noqa: S102 -- executing repo patch functions
        compile(
            patched_src[a_start:a_end]
            + "\n\n"
            + egress_src
            + "\n\n"
            + patched_src[c_start:c_end],
            "agent/redact.py::postpasses",
            "exec",
        ),
        ns,
    )

    def fake_inner(
        text: str,
        *,
        _emit_audit: bool = True,
        _audit_counts_out: dict[str, int] | None = None,
        **_kwargs: Any,
    ) -> str:
        assert _emit_audit is False
        if _audit_counts_out is not None and "INNER_KEY" in text:
            _audit_counts_out["api_key"] = 1
        return text.replace("INNER_KEY", "***")

    ns["redact_sensitive_text"] = fake_inner

    opaque = "Opaque" + "Bearer" + "Token1234567890"
    with caplog.at_level(logging.WARNING, logger="test_hermes_postpass"):
        out_egress = ns["redact_for_egress"](f"INNER_KEY Bearer {opaque}")
    assert opaque not in out_egress
    assert len(caplog.records) == 1
    assert caplog.records[0].getMessage() == (
        "tool_output_secret_redacted category=api_key,bearer_token source=egress count=2"
    )

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="test_hermes_postpass"):
        out_code = ns["redact_code_output"]("INNER_KEY\nMY_SECRET=val9999999999")
    assert "val9999999999" not in out_code
    assert len(caplog.records) == 1
    assert caplog.records[0].getMessage() == (
        "tool_output_secret_redacted category=api_key,env_dump source=execute_code count=2"
    )


def test_code_literals_url_values_and_brace_templates() -> None:
    mod = _load_code_literals_module()
    redact = mod.redact_code_literal_secrets_with_counts

    safe_urls = [
        'api_key = "https://example.com/callback?auth=true"',
        'api_key = "https://example.com/callback?token=placeholder"',
        'sas_token = "https://acct.blob.core.windows.net/c/f?sv=2024&sig="',
        'connection_string = "https://{user}:{pw}@db.example.com/api"',
        'connection_string = "https://svcuser:{pw}@db.example.com/api"',
        'api_key = "https://example.com/api?token={tok}"',
        'api_key = "https://example.com/api?token={{tok}}"',
        'api_key = "https://example.com/api?token=${TOKEN}"',
        'connection_string = "https://user:password@db.example.com/api"',
        'api_key = "https://example.com/callback?auth=read-only"',
        'connection_string = "postgresql://db.local:5432/app"',
        'connection_string = "sqlite:///var/lib/campo/state.db"',
        'connection_string = "postgresql://{user}:{pw}@db.local:5432/app"',
        'connection_string = "postgresql://app:${DB_PASS}@db.local:5432/app"',
    ]
    for line in safe_urls:
        out, counts = redact(line)
        assert out == line, f"unexpectedly redacted safe URL: {line!r} -> {out!r}"
        assert counts == {}, (line, counts)

    # Path templates must not exempt a real query secret, and real userinfo stays redacted.
    for leaky, forbidden, expected_cat in [
        (
            'api_key = "https://example.com/api/{tenant}?token=REAL999xyz=="',
            "REAL999xyz",
            "api_key",
        ),
        (
            'connection_string = "https://svcuser:S3cr3tPass!@db.example.com/api"',
            "S3cr3tPass!",
            "connection_string",
        ),
        (
            'connection_string = "postgresql://svc:S3cr3tPass!@db.local:5432/app"',
            "S3cr3tPass!",
            "connection_string",
        ),
        (
            'connection_string = "redis://:S3cr3tPass!@cache.internal:6379/0"',
            "S3cr3tPass!",
            "connection_string",
        ),
    ]:
        out, counts = redact(leaky)
        assert forbidden not in out, leaky
        assert counts == {expected_cat: 1}, (leaky, counts)


def test_code_literals_preserves_inline_and_ellipsis_masks_without_double_count() -> (
    None
):
    mod = _load_code_literals_module()
    redact = mod.redact_code_literal_secrets_with_counts

    already_masked = [
        'connection_string = "https://user:***@db.example.com/api"',
        'sas_token = "https://acct.blob.core.windows.net/c/f?sv=2024&sig=***"',
        'connection_string = "postgres://svcuser:***@db.local:5432/app"',
        'connection_string = "Server=db.local;Password=***;Encrypt=true"',
        'sas_token = "sv=2024-05-01&sig=***"',
        'api_key = "sk-pro...EFGH"',
        'api_key = "ghp_ab...1234"',
        'access_token = "Bearer eyJhbG...wxyz"',
        'api_key = "«redacted:sk-…»"',
    ]
    for line in already_masked:
        out, counts = redact(line)
        assert out == line, f"overwrote already-masked value: {line!r} -> {out!r}"
        assert counts == {}, (line, counts)

    # Real secrets embedding '***' mid-word or long non-ellipsis bodies still redact.
    for leaky, forbidden in [
        ('password = "p@ss***word123"', "word123"),
        ('password = "mySecret...moreDataHere123"', "moreDataHere123"),
    ]:
        out, counts = redact(leaky)
        assert forbidden not in out, leaky
        assert counts == {"credential": 1}, (leaky, counts)


def test_code_literals_keeps_prefixed_keys_and_headers_excluded() -> None:
    mod = _load_code_literals_module()
    redact = mod.redact_code_literal_secrets_with_counts
    for line in [
        "CONFIG = {'BRAVE_API_KEY': 'fixture-value-1234567890'}",
        'DB_PASSWORD = "fixture-value-1234567890"',
        'x-api-key = "fixture-value-1234567890"',
        'print("Enter password:", user_input, "Welcome_12345")',
        'msg = "api_key:" + fmt("value_123456")',
        "msg = 'password: ' + fmt('value_123456')",
    ]:
        out, counts = redact(line)
        assert out == line, (line, out)
        assert counts == {}, (line, counts)
    out, counts = redact('# don\'t share: api_key = "SuperSecretValue123!"')
    assert "SuperSecretValue123!" not in out
    assert counts == {"api_key": 1}
