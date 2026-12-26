"""Exercise the requested-permission report patch with synthetic runs."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
IMAGE_DIR = ROOT / "components/orchestration/paperclip/image"
PATCH_PATH = IMAGE_DIR / "paperclip-hermes-requested-permission.patch"
EXECUTE_FILE = "packages/adapters/hermes/src/gateway/server/execute.ts"
HELPER_FILE = "packages/adapters/hermes/src/gateway/server/requested-permission.ts"
CONFIG_FILE = "packages/adapters/hermes/src/gateway/server/config-schema.ts"


def _patch_section(file_path: str) -> str:
    patch = PATCH_PATH.read_text(encoding="utf-8")
    return patch.split(f"+++ b/{file_path}\n", 1)[1].split("diff --git ", 1)[0]


def _new_file(file_path: str) -> str:
    section = _patch_section(file_path)
    lines = [
        line[1:]
        for line in section.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    ]
    return "\n".join(lines) + "\n"


def _execute_block() -> str:
    section = _patch_section(EXECUTE_FILE)
    start = section.index("+  const requestedPermission = reportRequestedPermission(")
    end = section.index("   const body = buildRunBody(ctx, sessionKey);", start)
    return (
        "\n".join(
            line[1:] for line in section[start:end].splitlines() if line.startswith("+")
        )
        + "\n"
    )


def _run_probe(tmp_path: Path, cases: list[dict[str, object]]) -> list[dict[str, Any]]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to execute the patch's TypeScript")
    payload = {
        "helper": _new_file(HELPER_FILE),
        "block": _execute_block(),
        "cases": cases,
    }
    driver = r"""
(async () => {
const { stripTypeScriptTypes } = require("node:module");
const input = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const helperJs = stripTypeScriptTypes(input.helper, { mode: "strip" })
  .replace("export function reportRequestedPermission", "function reportRequestedPermission");
const reportRequestedPermission = new Function(
  helperJs + "; return reportRequestedPermission;",
)();
const blockJs = input.block;
const results = [];
for (const testCase of input.cases) {
  const logs = [];
  const ctx = {
    config: {
      requestedPermission: testCase.value,
      refuseRestricted: testCase.refusalEnabled,
    },
    onLog: async (stream, chunk) => { logs.push({ stream, chunk }); },
  };
  const run = new Function(
    "ctx", "redactText", "reportRequestedPermission",
    `let providerPosts = 0;
     const fetchJson = async () => { providerPosts += 1; return {}; };
     return (async () => {
       ${blockJs}
       await fetchJson("http://hermes.invalid/v1/runs");
       return { continued: true, providerPosts };
     })();`,
  );
  // The early return in the patch must prevent the next provider request.
  const result = await run(ctx, (text) => text.replaceAll("secret", "[redacted]"), reportRequestedPermission);
  results.push({ ...result, logs, providerPosts: result.providerPosts ?? 0 });
}
process.stdout.write(JSON.stringify(results));
})().catch((error) => { console.error(error); process.exit(1); });
"""
    # The probe uses a local Node binary and only synthetic values.
    probe = tmp_path / "probe.cjs"
    probe.write_text(driver, encoding="utf-8")
    proc = subprocess.run(  # noqa: S603
        [node, str(probe)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=False,
        timeout=20,
        env={"PATH": os.environ.get("PATH", "")},
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_requested_permission_schema_is_report_only_by_default() -> None:
    section = _patch_section(CONFIG_FILE)
    assert 'key: "requestedPermission"' in section
    assert '{ value: "read-only", label: "Read-only" }' in section
    assert '{ value: "workspace-write", label: "Workspace write" }' in section
    assert '{ value: "danger-full-access", label: "Danger: full access" }' in section
    assert 'key: "refuseRestricted"' in section
    assert "default: false" in section
    assert (
        "paperclip-hermes-requested-permission.patch baseline managed reporting-line"
        in (IMAGE_DIR / "series").read_text(encoding="utf-8")
    )


def test_restricted_and_undeclared_values_warn_without_refusing_by_default(
    tmp_path: Path,
) -> None:
    cases = [
        {"value": "read-only", "refusalEnabled": False},
        {"value": "workspace-write", "refusalEnabled": False},
        {"value": None, "refusalEnabled": False},
        {"value": "unexpected", "refusalEnabled": False},
        {"value": "danger-full-access", "refusalEnabled": False},
    ]
    rows = _run_probe(tmp_path, cases)
    for row in rows[:4]:
        assert row["continued"] is True
        assert row["providerPosts"] == 1
        assert len(row["logs"]) == 1
        assert row["logs"][0]["stream"] == "stderr"
        assert "report-only mode" in row["logs"][0]["chunk"]
    assert rows[4]["continued"] is True
    assert rows[4]["providerPosts"] == 1
    assert rows[4]["logs"] == []


def test_opt_in_returns_before_the_next_provider_request(tmp_path: Path) -> None:
    cases = [
        {"value": "read-only", "refusalEnabled": True},
        {"value": "workspace-write", "refusalEnabled": True},
        {"value": None, "refusalEnabled": True},
        {"value": "unexpected", "refusalEnabled": True},
        {"value": "danger-full-access", "refusalEnabled": True},
    ]
    rows = _run_probe(tmp_path, cases)
    for row in rows[:4]:
        assert row["errorCode"] == "hermes_gateway_requested_permission_refused"
        assert row["providerPosts"] == 0
        assert "continued" not in row
        assert len(row["logs"]) == 1
        assert "before POST /v1/runs" in row["logs"][0]["chunk"]
    assert rows[4]["continued"] is True
    assert rows[4]["providerPosts"] == 1
    assert rows[4]["logs"] == []


def test_unknown_values_are_redacted_in_operator_warnings(tmp_path: Path) -> None:
    rows = _run_probe(
        tmp_path,
        [{"value": "secret-unexpected", "refusalEnabled": False}],
    )
    warning = rows[0]["logs"][0]["chunk"]
    assert "[redacted]-unexpected" in warning
    assert "secret-unexpected" not in warning
