"""The refusal that replaces hermes_local runs (CAM-966), run against a stub Hermes."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PATCH = (
    ROOT
    / "components/orchestration/paperclip/image/paperclip-hermes-local-refusal.patch"
)
PLANTED = {
    "PAPERCLIP_API_KEY": "planted-token",
    "PAPERCLIP_RUN_ID": "planted-run",
    "PAPERCLIP_TASK_ID": "planted-task",
}
HELP = "printf 'commands:\\n  ensure  x\\n  attach  y\\n'"

DRIVER = """
const m = await import(process.argv[1]);
const command = process.argv[2];
console.log(JSON.stringify({
  execute: await m.refuseExecution(command),
  environment: await m.refuseEnvironment(command),
}));
"""


def refuse(tmp_path: Path, body: str | None) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to execute the Paperclip TypeScript module")
    module = tmp_path / "refusal.ts"
    added = PATCH.read_text(encoding="utf-8").split("\n@@ ", 1)[1].splitlines()[1:]
    module.write_text("".join(f"{line[1:]}\n" for line in added), encoding="utf-8")
    hermes = tmp_path / "hermes"
    if body is not None:
        # `export -p` lists exactly what the shell was given, plus its own PWD.
        hermes.write_text(
            f'#!/bin/sh\necho "$*" >>{tmp_path}/args\n'
            f"export -p >>{tmp_path}/env\n{body}\n",
            encoding="utf-8",
        )
        hermes.chmod(0o755)
    done = subprocess.run(  # noqa: S603 -- local node running this repository's patch
        [
            node,
            "--experimental-strip-types",
            "--input-type=module",
            "-e",
            DRIVER,
            str(module),
            str(hermes),
        ],
        env={"PATH": "/usr/bin:/bin", **PLANTED},
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(done.stdout)


def messages(result: dict) -> list[str]:
    execution, environment = result["execute"], result["environment"]
    assert execution["exitCode"] == 1
    assert execution["errorCode"] == "hermes_local_refused"
    assert "errorFamily" not in execution
    assert environment["status"] == "fail"
    assert [check["level"] for check in environment["checks"]] == ["error"]
    both = [execution["errorMessage"], environment["checks"][0]["message"]]
    for message in both:
        assert "hermes_gateway" in message
        assert "--yolo" in message
    return both


def test_modern_hermes_is_refused(tmp_path: Path) -> None:
    for message in messages(refuse(tmp_path, HELP)):
        assert message.startswith("This Hermes has gateway support")


@pytest.mark.parametrize(
    "body",
    [
        None,
        "exit 3",
        f"{HELP}; exit 1",
        "echo ensure and attach, in prose",
        f"{HELP}; exec sleep 30",
    ],
    ids=["missing", "error", "non-zero", "odd-output", "timeout"],
)
def test_unknown_hermes_is_refused(tmp_path: Path, body: str | None) -> None:
    for message in messages(refuse(tmp_path, body)):
        assert message.startswith("Campo could not tell")


def test_probe_is_the_only_child_and_gets_no_run_details(tmp_path: Path) -> None:
    refuse(tmp_path, HELP)
    args = (tmp_path / "args").read_text(encoding="utf-8")
    env = (tmp_path / "env").read_text(encoding="utf-8")
    assert args.splitlines() == ["gateway --help"] * 2
    assert "planted" not in args + env
    names = {line.split()[1].split("=")[0] for line in env.splitlines()}
    assert names == {"PATH", "HOME", "HERMES_HOME", "PWD"}
