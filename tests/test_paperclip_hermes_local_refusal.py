"""The static refusal that replaces hermes_local runs (CAM-966).

The upstream adapter source is not in this repository, so the tests run what the patch
holds: the new refusal module, and the start of `execute` and `testEnvironment` up to
the line the patch adds. Any step added before that line would run here too.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
IMAGE_DIR = ROOT / "components/orchestration/paperclip/image"
PATCH = IMAGE_DIR / "paperclip-hermes-local-refusal.patch"
SERVER = "packages/adapters/hermes/src/server"
PLANTED = {
    "PAPERCLIP_API_KEY": "planted-token",
    "PAPERCLIP_RUN_ID": "planted-run",
    "PAPERCLIP_TASK_ID": "planted-task",
    "PAPERCLIP_WAKE_PAYLOAD_JSON": "planted-wake",
}
STATIC_PREFIX = "hermes_local is refused."
PATHS = ["execute", "managed", "non-managed"]

DRIVER = """
const m = await import(process.argv[1]);
const [command, path] = process.argv.slice(2);
const config = { hermesCommand: command, env: { ...process.env } };
if (path === "managed") config.managedAiRouting = { provider: "x" };
const ctx = {
  config, runId: "planted-run", authToken: "planted-token",
  context: { taskId: "planted-task" },
};
const run = path === "execute" ? m.execute : m.testEnvironment;
console.log(JSON.stringify(await run(ctx)));
"""


def file_section(name: str) -> str:
    patch = PATCH.read_text(encoding="utf-8")
    sections = re.split(r"^(?=diff --git )", patch, flags=re.MULTILINE)
    (found,) = [s for s in sections if s.startswith(f"diff --git a/{SERVER}/{name} ")]
    return found


def hooked_function(file: str, function: str) -> str:
    """The patched function from its first line to the refusal it returns."""
    new_side = [
        line[1:] for line in file_section(file).splitlines() if line[:1] in (" ", "+")
    ]
    start = new_side.index(f"export async function {function}(")
    end = next(
        index
        for index in range(start, len(new_side))
        if new_side[index].lstrip().startswith("if (REFUSED) return refuse")
    )
    return "\n".join([*new_side[start : end + 1], "}", ""])


def refuse(tmp_path: Path, path: str, command: Path) -> str:
    """Call one patched entry point and return the message it refuses with."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to execute the Paperclip TypeScript module")
    added = file_section("refuse-hermes-local.ts").split("\n@@ ", 1)[1]
    source = "".join(f"{line[1:]}\n" for line in added.splitlines()[1:])
    module = tmp_path / "hooked.ts"
    module.write_text(
        source
        + "const resolveHermesCommand = (config: any) => config.hermesCommand;\n"
        + hooked_function("execute.ts", "execute")
        + hooked_function("test.ts", "testEnvironment"),
        encoding="utf-8",
    )
    done = subprocess.run(  # noqa: S603 -- local node running this repository's patch
        [
            node,
            "--experimental-strip-types",
            "--input-type=module",
            "-e",
            DRIVER,
            str(module),
            str(command),
            path,
        ],
        env={"PATH": "/usr/bin:/bin", **PLANTED},
        capture_output=True,
        text=True,
        check=True,
    )
    result = json.loads(done.stdout)
    if path == "execute":
        assert result["exitCode"] == 1
        assert result["errorCode"] == "hermes_local_refused"
        # Paperclip retries results marked with an error family as transient.
        assert "errorFamily" not in result
        message = result["errorMessage"]
    else:
        assert result["status"] == "fail"
        (check,) = result["checks"]
        assert (check["level"], check["code"]) == ("error", "hermes_local_refused")
        message = check["message"]
    assert message.startswith(STATIC_PREFIX)
    assert "hermes_gateway" in message
    assert "--yolo" in message
    assert "docs/hermes-local-migration.md" in message
    return str(message)


@pytest.mark.parametrize("path", PATHS)
def test_hermes_local_is_refused_without_spawning_command(
    tmp_path: Path, path: str
) -> None:
    marker = tmp_path / "spawned"
    hermes = tmp_path / "hermes"
    hermes.write_text(
        f'#!/bin/sh\necho "$*" >>{marker}\nexit 0\n',
        encoding="utf-8",
    )
    hermes.chmod(0o755)
    refuse(tmp_path, path, hermes)
    assert not marker.exists()


@pytest.mark.parametrize("path", PATHS)
def test_missing_command_returns_same_static_refusal(tmp_path: Path, path: str) -> None:
    missing = tmp_path / "missing-hermes"
    refuse(tmp_path, path, missing)


def test_refusal_module_has_no_subprocess_imports() -> None:
    source = file_section("refuse-hermes-local.ts")
    assert "node:child_process" not in source
    assert "execFile" not in source
    assert "probeHermes" not in source


def test_patch_leaves_hermes_gateway_alone() -> None:
    patch = PATCH.read_text(encoding="utf-8")
    assert re.findall(r"^diff --git a/(\S+)", patch, flags=re.MULTILINE) == [
        f"{SERVER}/execute.ts",
        f"{SERVER}/refuse-hermes-local.ts",
        f"{SERVER}/test.ts",
    ]


def test_patch_applies_after_the_full_response_patch() -> None:
    series = (IMAGE_DIR / "series").read_text(encoding="utf-8").splitlines()
    assert series.index(
        "paperclip-hermes-full-response.patch reporting-line"
    ) < series.index("paperclip-hermes-local-refusal.patch reporting-line")
