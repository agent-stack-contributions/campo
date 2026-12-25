"""Tests for untruncated Hermes replies and Zulip placeholder replacement order."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
IMAGE_DIR = ROOT / "components/orchestration/paperclip/image"
SERIES = IMAGE_DIR / "series"
HERMES_PATCH = IMAGE_DIR / "paperclip-hermes-full-response.patch"
ZULIP_PATCH = IMAGE_DIR / "paperclip-zulip-placeholder-ordering.patch"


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


def _run_node(script: str, modules: dict[str, str]) -> dict[str, object]:
    """Strip TypeScript types from extracted modules and run a Node.js check."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to execute Paperclip TypeScript helpers")
    payload = json.dumps({"modules": modules, "script": script})
    driver = r"""
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const { stripTypeScriptTypes } = require("node:module");

const input = JSON.parse(fs.readFileSync(0, "utf8"));
const dir = fs.mkdtempSync(path.join(os.tmpdir(), "campo-ts-test-"));
(async () => {
  try {
    const urls = {};
    for (const [name, source] of Object.entries(input.modules)) {
      const js = stripTypeScriptTypes(source, { mode: "strip" });
      const file = path.join(dir, name.replace(/\.ts$/, ".mjs"));
      fs.writeFileSync(file, js, "utf8");
      urls[name] = pathToFileURL(file).href;
    }
    const runner = new Function("urls", "return (async () => {\n" + input.script + "\n})();");
    const result = await runner(urls);
    process.stdout.write(JSON.stringify(result));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(  # noqa: S603 -- fixed local node binary executing repo patch code
        [node, "-e", driver],
        input=payload,
        text=True,
        capture_output=True,
        check=True,
    )
    return dict(json.loads(proc.stdout))


def test_patches_listed_for_reporting_line() -> None:
    """Both patches must apply only to the reporting-line Paperclip variant."""
    entries = SERIES.read_text(encoding="utf-8").splitlines()
    assert "paperclip-hermes-full-response.patch reporting-line" in entries
    assert "paperclip-zulip-placeholder-ordering.patch reporting-line" in entries


def test_zulip_client_adapter_and_chat_channels_wiring() -> None:
    """Zulip deleteMessage, capability flag, and chat-channels wiring are present."""
    patch = ZULIP_PATCH.read_text(encoding="utf-8")
    assert "async deleteMessage(messageId: number, timeoutMs = 15_000)" in patch
    assert 'method: "DELETE"' in patch
    assert "async deleteMessage(_threadId: string, messageId: string)" in patch
    assert "Invalid Zulip message ID for delete" in patch
    assert "messageDeletes: true," in patch
    assert "replaceZulipPlaceholder({" in patch
    assert 'fallbackState.reason === "placeholder_deleted"' in patch
    assert 'action: "chat.publication_edit_window_superseded"' in patch


def test_replace_zulip_placeholder_behavior() -> None:
    """Execute server/src/services/zulip/placeholder.ts under Node.js."""
    placeholder_ts = _extract_added_file(
        ZULIP_PATCH.read_text(encoding="utf-8"),
        "server/src/services/zulip/placeholder.ts",
    )
    script = """
const { replaceZulipPlaceholder } = await import(urls["placeholder.ts"]);
const cases = {};

// 1. Non-progress reply deletes placeholder before posting and marks deleted.
{
  const events = [];
  const res = await replaceZulipPlaceholder({
    isProgressUpdate: false,
    isResourceUnavailableError: () => false,
    beforeDeletePost: async () => { events.push("before"); },
    deletePlaceholder: async () => { events.push("delete"); },
    editOrPost: async () => { events.push("editOrPost"); return { id: "edited" }; },
    postFinal: async () => { events.push("post"); return { id: "posted" }; },
    onPlaceholderDeleted: () => { events.push("marked"); },
  });
  cases.happy = { events, res };
}

// 2. Authorization change in beforeDeletePost aborts before deleting or posting.
{
  const events = [];
  let threw = false;
  try {
    await replaceZulipPlaceholder({
      isProgressUpdate: false,
      isResourceUnavailableError: () => false,
      beforeDeletePost: async () => { events.push("before"); throw new Error("changed"); },
      deletePlaceholder: async () => { events.push("delete"); },
      editOrPost: async () => { events.push("editOrPost"); return { id: "edited" }; },
      postFinal: async () => { events.push("post"); return { id: "posted" }; },
      onPlaceholderDeleted: () => { events.push("marked"); },
    });
  } catch {
    threw = true;
  }
  cases.authAbort = { events, threw };
}

// 3. Already-deleted placeholder (404/410) still posts fresh final reply.
{
  const events = [];
  const res = await replaceZulipPlaceholder({
    isProgressUpdate: false,
    isResourceUnavailableError: (err) => err && err.status === 404,
    deletePlaceholder: async () => { events.push("delete404"); throw { status: 404 }; },
    editOrPost: async () => { events.push("editOrPost"); return { id: "edited" }; },
    postFinal: async () => { events.push("post"); return { id: "posted" }; },
    onPlaceholderDeleted: () => { events.push("marked"); },
  });
  cases.alreadyDeleted = { events, res };
}

// 4. Realm disallows delete (400) -> falls back to editOrPost.
{
  const events = [];
  const res = await replaceZulipPlaceholder({
    isProgressUpdate: false,
    isResourceUnavailableError: () => false,
    deletePlaceholder: async () => { events.push("delete400"); throw { status: 400 }; },
    editOrPost: async () => { events.push("edit"); return { id: "edited" }; },
    postFinal: async () => { events.push("post"); return { id: "posted" }; },
    onPlaceholderDeleted: () => { events.push("marked"); },
  });
  cases.deleteForbiddenEdit = { events, res };
}

// 5. Delete fails AND edit fails with edit-window-expired fallback -> posts once.
{
  const events = [];
  const res = await replaceZulipPlaceholder({
    isProgressUpdate: false,
    isResourceUnavailableError: () => false,
    deletePlaceholder: async () => { events.push("delete400"); throw { status: 400 }; },
    editOrPost: async () => { events.push("editFallbackPost"); return { id: "fallback" }; },
    postFinal: async () => { events.push("post"); return { id: "posted" }; },
    onPlaceholderDeleted: () => { events.push("marked"); },
  });
  cases.editWindowFallback = { events, res };
}

// 6. Delete fails AND editOrPost throws 500 -> rethrows without posting again.
{
  const events = [];
  let threw = false;
  try {
    await replaceZulipPlaceholder({
      isProgressUpdate: false,
      isResourceUnavailableError: () => false,
      deletePlaceholder: async () => { events.push("delete400"); throw { status: 400 }; },
      editOrPost: async () => { events.push("edit500"); throw { status: 500 }; },
      postFinal: async () => { events.push("post"); return { id: "posted" }; },
      onPlaceholderDeleted: () => { events.push("marked"); },
    });
  } catch (err) {
    threw = err && err.status === 500;
  }
  cases.editServerError = { events, threw };
}

// 7. Progress updates stay in place and never call deletePlaceholder.
{
  const events = [];
  const res = await replaceZulipPlaceholder({
    isProgressUpdate: true,
    isResourceUnavailableError: () => false,
    beforeDeletePost: async () => { events.push("before"); },
    deletePlaceholder: async () => { events.push("delete"); },
    editOrPost: async () => { events.push("editOrPost"); return { id: "edited" }; },
    postFinal: async () => { events.push("post"); return { id: "posted" }; },
    onPlaceholderDeleted: () => { events.push("marked"); },
  });
  cases.progressUpdate = { events, res };
}

return cases;
"""
    cases = _run_node(script, {"placeholder.ts": placeholder_ts})
    assert cases["happy"] == {
        "events": ["before", "delete", "post", "marked"],
        "res": {"id": "posted"},
    }
    assert cases["authAbort"] == {"events": ["before"], "threw": True}
    assert cases["alreadyDeleted"] == {
        "events": ["delete404", "post", "marked"],
        "res": {"id": "posted"},
    }
    assert cases["deleteForbiddenEdit"] == {
        "events": ["delete400", "edit"],
        "res": {"id": "edited"},
    }
    assert cases["editWindowFallback"] == {
        "events": ["delete400", "editFallbackPost"],
        "res": {"id": "fallback"},
    }
    assert cases["editServerError"] == {
        "events": ["delete400", "edit500"],
        "threw": True,
    }
    assert cases["progressUpdate"] == {
        "events": ["editOrPost"],
        "res": {"id": "edited"},
    }


def test_hermes_full_response_patch_and_expression() -> None:
    """Both Hermes adapters keep 2,000-char summary and emit full finalResponse."""
    patch = HERMES_PATCH.read_text(encoding="utf-8")
    assert "packages/adapters/hermes/src/gateway/server/execute.ts" in patch
    assert "packages/adapters/hermes/src/server/execute.ts" in patch
    matches = re.findall(
        r"^\+\s*(\.\.\.\([^\n]+\n\+\s*\? \{ finalResponse: \{ disposition: "
        r'"final", text: \w+(?:\.\w+)? \} \}\n\+\s*: \{\}\),)',
        patch,
        flags=re.MULTILINE,
    )
    assert len(matches) == 2
    gateway_expr = matches[0].replace("\n+", "\n")
    cli_expr = matches[1].replace("\n+", "\n")
    script = f"""
const longText = "A".repeat(3500);
function mapGateway(exitCode, output) {{
  const mapped = {{ exitCode }};
  return {{
    summary: output ? output.slice(0, 2_000) : undefined,
    resultJson: {{
      output: output ?? "",
      {gateway_expr}
    }},
  }};
}}
function mapCli(exitCode, response) {{
  const result = {{ exitCode }};
  const parsed = {{ response }};
  return {{
    summary: parsed.response ? parsed.response.slice(0, 2000) : undefined,
    resultJson: {{
      result: parsed.response || "",
      {cli_expr}
    }},
  }};
}}
return {{
  gatewayOk: mapGateway(0, longText),
  gatewayFail: mapGateway(1, longText),
  cliOk: mapCli(0, longText),
  cliFail: mapCli(2, longText),
}};
"""
    result = _run_node(script, {})
    for ok_key, fail_key in (("gatewayOk", "gatewayFail"), ("cliOk", "cliFail")):
        ok_data = result[ok_key]
        fail_data = result[fail_key]
        assert isinstance(ok_data, dict)
        assert isinstance(fail_data, dict)
        assert len(ok_data["summary"]) == 2000
        assert ok_data["resultJson"]["finalResponse"] == {
            "disposition": "final",
            "text": "A" * 3500,
        }
        assert "finalResponse" not in fail_data["resultJson"]
