"""Exercise the patched parking adapter and server sweep over real Unix sockets."""

import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGE = ROOT / "components/orchestration/paperclip/image"
PATCH = IMAGE / "paperclip-worker-parking.patch"
PROBE = Path(__file__).with_name("worker-parking-runtime.mjs")


def added_source(patch_text, path):
    section = patch_text.split(f"+++ b/{path}\n", 1)[1]
    if "\ndiff --git " in section:
        section = section.split("\ndiff --git ", 1)[0]
    lines = []
    for line in section.splitlines():
        if line.startswith("+"):
            lines.append(line[1:])
        elif line.startswith(" "):
            lines.append(line[1:])
        elif line.startswith("@@"):
            lines.append("")
    return "\n".join(lines) + "\n"


def test_worker_parking_runtime(tmp_path):
    node = shutil.which("node")
    assert node, "node binary required on PATH"
    text = PATCH.read_text()
    paths = [
        "packages/adapters/hermes/src/gateway/server/execute.ts",
        "packages/adapters/hermes/src/gateway/server/worker-parking.ts",
        "server/src/services/hermes-worker-parking.ts",
        "server/src/services/hermes-capacity.ts",
    ]
    modules = []
    for index, path in enumerate(paths):
        module = tmp_path / f"source-{index}.ts"
        module.write_text(added_source(text, path))
        modules.append(str(module))
    result = subprocess.run(  # noqa: S603 -- local probe against the patched TypeScript slice
        [node, str(PROBE), *modules],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "worker parking runtime probes passed"
