"""Checks for hiring limits and Zulip delivery in the Paperclip patches."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

IMAGE = Path(__file__).resolve().parents[1] / "components/orchestration/paperclip/image"


def _added(patch_name: str, file_path: str) -> str:
    patch = (IMAGE / patch_name).read_text(encoding="utf-8")
    section = patch.split(f"+++ b/{file_path}\n", 1)[1].split("diff --git ", 1)[0]
    return "\n".join(line[1:] for line in section.splitlines() if line.startswith("+"))


def test_approved_hires_keep_the_requesting_agents_limits() -> None:
    patch = "paperclip-reporting-line.patch"
    approvals = _added(
        patch, "server/src/modules/agent-lifecycle/adapters/approvals.ts"
    )
    assert "approval?.requestedByAgentId ?? null" in approvals
    assert "{ requestedByAgentId, createdByUserId:" in approvals
    hiring = _added(patch, "server/src/services/agent-hiring.ts")
    assert "options?.createdByAgentId ?? options?.requestedByAgentId" in hiring
    assert "await assertReportingLineMove(txDb, existing" in hiring
    # An agent cannot name another agent as the requester.
    routes = _added(patch, "server/src/routes/approvals.ts")
    assert (
        'approvalInput.type === "hire_agent" && actor.actorType === "agent"' in routes
    )


def test_changed_zulip_address_needs_the_api_key_again(tmp_path: Path) -> None:
    patch = "paperclip-zulip-chat-channel.patch"
    channels = _added(patch, "server/src/services/chat-channels.ts")
    guard = channels.index("!isSameZulipSite(supplied.siteUrl, values.siteUrl)")
    assert "Enter the bot's API key again" in channels[guard:]

    helper = _added(patch, "server/src/services/zulip/credentials.ts")
    start = helper.index("export function isSameZulipSite(")
    end = helper.index("export async function verifyZulipCredentials(")
    client = _added(patch, "server/src/services/zulip/client.ts")
    client = client[: client.index("export class ZulipApiError")]
    node = shutil.which("node")
    assert node, "node binary required on PATH"
    probe = tmp_path / "probe.mjs"
    probe.write_text(
        """
import assert from "node:assert/strict";
import { stripTypeScriptTypes } from "node:module";
const js = stripTypeScriptTypes(process.env.SOURCE, { mode: "strip" }).replaceAll("export function", "function");
const same = new Function(js + "; return isSameZulipSite;")();
assert.equal(same("https://Chat.example.test/", "https://chat.example.test"), true);
assert.equal(same("https://other.example.test", "https://chat.example.test"), false);
assert.equal(same("https://chat.example.test/b", "https://chat.example.test/a"), false);
assert.equal(same("not a url", "https://chat.example.test"), false);
assert.equal(same("https://chat.example.test", undefined), false);
""",
        encoding="utf-8",
    )
    subprocess.run(  # noqa: S603 -- runs a local probe against the patched TypeScript
        [node, str(probe)],
        env={**os.environ, "SOURCE": client + "\n" + helper[start:end]},
        check=True,
        timeout=20,
    )


def test_long_zulip_replies_are_recorded_part_by_part() -> None:
    patch = "paperclip-zulip-chat-channel.patch"
    parts = _added(patch, "server/src/services/chat-publication-text-parts.ts")
    adapter = _added(patch, "server/src/services/zulip/adapter.ts")

    def limit(source: str, name: str) -> int:
        value = source.split(f"const {name} = ", 1)[1].split(";", 1)[0]
        return int(value.replace("_", ""))

    # Otherwise the adapter splits a part again, without a record for each piece.
    assert limit(parts, "ZULIP_PART_CHARS") < limit(adapter, "MAX_ZULIP_MESSAGE_CHARS")
    channels = _added(patch, "server/src/services/chat-channels.ts")
    assert 'provider === "microsoft-teams" ||\n      provider === "zulip"' in channels
    assert adapter.count("await this.sendFollowingChunk(target, chunk)") == 2
