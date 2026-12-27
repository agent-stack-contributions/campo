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
    assert "isNonRetryableDeleteRejection: isZulipDeleteRejectionError" in patch
    assert 'fallbackState.reason === "placeholder_deleted"' in patch
    assert 'action: "chat.publication_edit_window_superseded"' in patch


def test_replace_zulip_placeholder_behavior() -> None:
    """Execute server/src/services/zulip/placeholder.ts under Node.js."""
    placeholder_ts = _extract_added_file(
        ZULIP_PATCH.read_text(encoding="utf-8"),
        "server/src/services/zulip/placeholder.ts",
    )
    script = """
const { isZulipDeleteRejectionError, replaceZulipPlaceholder } = await import(urls["placeholder.ts"]);
const cases = {};

function zulipErr(status, code, message) {
  return Object.assign(new Error(message), { name: "ZulipApiError", status, code });
}

// Classifier checks
cases.classifier = {
  perm: isZulipDeleteRejectionError(zulipErr(400, "BAD_REQUEST", "You don't have permission to delete this message")),
  window: isZulipDeleteRejectionError(zulipErr(400, "BAD_REQUEST", "The time limit for deleting this message has passed")),
  other400: isZulipDeleteRejectionError(zulipErr(400, "BAD_REQUEST", "Invalid message id")),
  rate429: isZulipDeleteRejectionError(zulipErr(429, "RATE_LIMIT_HIT", "Rate limit exceeded")),
  auth401: isZulipDeleteRejectionError(zulipErr(401, "UNAUTHORIZED", "Invalid API key")),
  auth403: isZulipDeleteRejectionError(zulipErr(403, "BAD_REQUEST", "You don't have permission to delete this message")),
  srv503: isZulipDeleteRejectionError(zulipErr(503, "INTERNAL", "Service unavailable")),
  nonZulip: isZulipDeleteRejectionError(Object.assign(new Error("permission to delete"), { name: "Error", status: 400, code: "BAD_REQUEST" })),
  wrapped: isZulipDeleteRejectionError(new Error("outer", { cause: zulipErr(400, "BAD_REQUEST", "The time limit for deleting this message has passed") })),
};

// 1. Non-progress reply deletes placeholder before posting and marks deleted.
{
  const events = [];
  const res = await replaceZulipPlaceholder({
    isProgressUpdate: false,
    isResourceUnavailableError: () => false,
    isNonRetryableDeleteRejection: isZulipDeleteRejectionError,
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
      isNonRetryableDeleteRejection: isZulipDeleteRejectionError,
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
    isNonRetryableDeleteRejection: isZulipDeleteRejectionError,
    deletePlaceholder: async () => { events.push("delete404"); throw { status: 404 }; },
    editOrPost: async () => { events.push("editOrPost"); return { id: "edited" }; },
    postFinal: async () => { events.push("post"); return { id: "posted" }; },
    onPlaceholderDeleted: () => { events.push("marked"); },
  });
  cases.alreadyDeleted = { events, res };
}

// 4. Delete permission rejection (400 BAD_REQUEST) -> falls back to editOrPost.
{
  const events = [];
  const res = await replaceZulipPlaceholder({
    isProgressUpdate: false,
    isResourceUnavailableError: () => false,
    isNonRetryableDeleteRejection: isZulipDeleteRejectionError,
    deletePlaceholder: async () => { events.push("deletePerm"); throw zulipErr(400, "BAD_REQUEST", "You don't have permission to delete this message"); },
    editOrPost: async () => { events.push("edit"); return { id: "edited" }; },
    postFinal: async () => { events.push("post"); return { id: "posted" }; },
    onPlaceholderDeleted: () => { events.push("marked"); },
  });
  cases.deleteForbiddenEdit = { events, res };
}

// 5. Delete window expired AND editOrPost falls back -> posts once.
{
  const events = [];
  const res = await replaceZulipPlaceholder({
    isProgressUpdate: false,
    isResourceUnavailableError: () => false,
    isNonRetryableDeleteRejection: isZulipDeleteRejectionError,
    deletePlaceholder: async () => { events.push("deleteWindow"); throw zulipErr(400, "BAD_REQUEST", "The time limit for deleting this message has passed"); },
    editOrPost: async () => { events.push("editFallbackPost"); return { id: "fallback" }; },
    postFinal: async () => { events.push("post"); return { id: "posted" }; },
    onPlaceholderDeleted: () => { events.push("marked"); },
  });
  cases.editWindowFallback = { events, res };
}

// 6. Delete rejected AND editOrPost throws 500 -> rethrows without posting again.
{
  const events = [];
  let threw = false;
  try {
    await replaceZulipPlaceholder({
      isProgressUpdate: false,
      isResourceUnavailableError: () => false,
      isNonRetryableDeleteRejection: isZulipDeleteRejectionError,
      deletePlaceholder: async () => { events.push("deletePerm"); throw zulipErr(400, "BAD_REQUEST", "You don't have permission to delete this message"); },
      editOrPost: async () => { events.push("edit500"); throw { status: 500 }; },
      postFinal: async () => { events.push("post"); return { id: "posted" }; },
      onPlaceholderDeleted: () => { events.push("marked"); },
    });
  } catch (err) {
    threw = err && err.status === 500;
  }
  cases.editServerError = { events, threw };
}

// 7. Transient/ambiguous delete errors rethrow without calling editOrPost or postFinal.
cases.rethrowTransient = {};
for (const [label, err] of [
  ["rate429", zulipErr(429, "RATE_LIMIT_HIT", "Rate limit exceeded")],
  ["srv503", zulipErr(503, "INTERNAL", "Service unavailable")],
  ["timeout", Object.assign(new Error("timed out"), { name: "AbortError" })],
  ["network", new TypeError("fetch failed")],
  ["auth401", zulipErr(401, "UNAUTHORIZED", "Invalid API key")],
  ["auth403", zulipErr(403, "BAD_REQUEST", "You don't have permission to delete this message")],
  ["other400", zulipErr(400, "BAD_REQUEST", "Invalid message id")],
]) {
  const events = [];
  let threwSame = false;
  try {
    await replaceZulipPlaceholder({
      isProgressUpdate: false,
      isResourceUnavailableError: () => false,
      isNonRetryableDeleteRejection: isZulipDeleteRejectionError,
      deletePlaceholder: async () => { events.push("delete"); throw err; },
      editOrPost: async () => { events.push("editOrPost"); return { id: "edited" }; },
      postFinal: async () => { events.push("post"); return { id: "posted" }; },
      onPlaceholderDeleted: () => { events.push("marked"); },
    });
  } catch (caught) {
    threwSame = caught === err;
  }
  cases.rethrowTransient[label] = { events, threwSame };
}

// 8. Progress updates stay in place and never call deletePlaceholder.
{
  const events = [];
  const res = await replaceZulipPlaceholder({
    isProgressUpdate: true,
    isResourceUnavailableError: () => false,
    isNonRetryableDeleteRejection: isZulipDeleteRejectionError,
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
    assert cases["classifier"] == {
        "perm": True,
        "window": True,
        "other400": False,
        "rate429": False,
        "auth401": False,
        "auth403": False,
        "srv503": False,
        "nonZulip": False,
        "wrapped": True,
    }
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
        "events": ["deletePerm", "edit"],
        "res": {"id": "edited"},
    }
    assert cases["editWindowFallback"] == {
        "events": ["deleteWindow", "editFallbackPost"],
        "res": {"id": "fallback"},
    }
    assert cases["editServerError"] == {
        "events": ["deletePerm", "edit500"],
        "threw": True,
    }
    assert cases["rethrowTransient"] == {
        label: {"events": ["delete"], "threwSame": True}
        for label in (
            "rate429",
            "srv503",
            "timeout",
            "network",
            "auth401",
            "auth403",
            "other400",
        )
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


def test_zulip_delete_methods_and_invalid_message_400() -> None:
    """Test adapter ID validation, client DELETE/timeout, and 400 Invalid message(s)."""
    patch = ZULIP_PATCH.read_text(encoding="utf-8")
    placeholder_ts = _extract_added_file(
        patch, "server/src/services/zulip/placeholder.ts"
    )
    adapter_m = re.search(
        r"^\+(  async deleteMessage\(_threadId: string, messageId: string\): Promise<void> \{.*?^[+ ]  \})",
        patch,
        flags=re.MULTILINE | re.DOTALL,
    )
    client_m = re.search(
        r"^\+(  async deleteMessage\(messageId: number, timeoutMs = 15_000\): Promise<void> \{.*?^\+  \})",
        patch,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert adapter_m
    assert client_m
    adapter_method = "\n".join(line[1:] for line in adapter_m.group(1).splitlines())
    client_method = "\n".join(line[1:] for line in client_m.group(1).splitlines())
    wrapper_ts = (
        f"export class ZulipChatAdapter {{\n  client: any;\n  constructor(client: any) {{ this.client = client; }}\n{adapter_method}\n}}\n"
        f"export class ZulipClient {{\n  calls: any[] = [];\n"
        f"  async request(path: string, opts: any) {{ this.calls.push({{ path, opts }}); }}\n{client_method}\n}}\n"
    )
    script = """
const { isZulipDeleteRejectionError, isZulipMessageNotFoundError, replaceZulipPlaceholder } =
  await import(urls["placeholder.ts"]);
const { ZulipChatAdapter, ZulipClient } = await import(urls["methods.ts"]);

const client = new ZulipClient();
await client.deleteMessage(42);
await client.deleteMessage(99, 5000);
const adapter = new ZulipChatAdapter(client);
await adapter.deleteMessage("zulip:stream:1:dG9waWM", "77");
const badIds = [];
for (const bad of ["", "abc", "0", "-5", "1.5", "9007199254740993"]) {
  let threw = false;
  try { await adapter.deleteMessage("t", bad); } catch (e) { threw = /Invalid Zulip message ID/.test(e.message); }
  badIds.push(threw);
}

const err400 = Object.assign(new Error("Invalid message(s)"), { name: "ZulipApiError", status: 400, code: "BAD_REQUEST" });
const events = [];
const res = await replaceZulipPlaceholder({
  isProgressUpdate: false,
  isResourceUnavailableError: () => false,
  isNonRetryableDeleteRejection: isZulipDeleteRejectionError,
  deletePlaceholder: async () => { events.push("delete400"); throw err400; },
  editOrPost: async () => { events.push("edit"); return { id: "edited" }; },
  postFinal: async () => { events.push("post"); return { id: "posted" }; },
  onPlaceholderDeleted: () => { events.push("marked"); },
});
return {
  clientCalls: client.calls,
  badIds,
  notFound400: isZulipMessageNotFoundError(err400),
  deleteRej400: isZulipDeleteRejectionError(err400),
  events,
  res,
};
"""
    out = _run_node(
        script, {"placeholder.ts": placeholder_ts, "methods.ts": wrapper_ts}
    )
    assert out["clientCalls"] == [
        {
            "path": "/api/v1/messages/42",
            "opts": {"method": "DELETE", "timeoutMs": 15000},
        },
        {
            "path": "/api/v1/messages/99",
            "opts": {"method": "DELETE", "timeoutMs": 5000},
        },
        {
            "path": "/api/v1/messages/77",
            "opts": {"method": "DELETE", "timeoutMs": 15000},
        },
    ]
    assert out["badIds"] == [True] * 6
    assert out["notFound400"] is True
    assert out["deleteRej400"] is False
    assert out["events"] == ["delete400", "post", "marked"]
    assert out["res"] == {"id": "posted"}
