"""Wave 1 checks for Hermes tool-output secret redaction and boundary docs."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HERMES_IMAGE = ROOT / "components/agent-runtime/hermes/image"
PATCH_NAME = "hermes-tool-output-secret-redaction.patch"


def test_hermes_redaction_patch_registered_for_both_variants() -> None:
    series = (HERMES_IMAGE / "series").read_text(encoding="utf-8")
    assert f"{PATCH_NAME} baseline managed" in series
    assert (HERMES_IMAGE / PATCH_NAME).is_file()


def test_hermes_redaction_patch_stays_inside_agent_overlay() -> None:
    patch = (HERMES_IMAGE / PATCH_NAME).read_text(encoding="utf-8")
    targets = [
        line.removeprefix("+++ b/").strip()
        for line in patch.splitlines()
        if line.startswith("+++ b/")
    ]
    assert targets == ["agent/redact.py"]
    assert "_redact_code_literal_secrets" in patch
    assert "StreamingSecretRedactor" in patch
    assert "redact_with_audit" in patch
    assert "tool_output_secret_redacted" in patch
    assert "«redacted:{category}»" in patch


def test_architecture_docs_cover_redaction_boundaries() -> None:
    doc = (ROOT / "docs/architecture.md").read_text(encoding="utf-8")
    assert "## Tool-output secret redaction" in doc
    assert "read_file" in doc
    assert "search_files" in doc
    assert "terminal" in doc
    assert "codex_local" in doc
    assert "claude_local" in doc
    assert "can't intercept those tool outputs" in doc
