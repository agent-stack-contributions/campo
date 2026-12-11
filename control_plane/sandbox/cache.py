"""Preload a disposable guest before it has any service data or credentials."""

import argparse
import hashlib
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from control_plane.sandbox import paperclip_cli
from control_plane.sandbox.install import (
    HOME,
    ROOT,
    prepare_guest,
    require_empty_disk,
    require_guest,
    run,
)
from control_plane.sandbox.release import PACKAGE_DIR

PREPARED = HOME / "prepared"
PAPERCLIP_RUNTIME_TAG = "campo-prepared/paperclip:local"
MANAGED_HERMES_TAG = "campo-prepared/hermes:managed"
STANDING_HERMES_TAG = "campo-prepared/hermes:local"
PAPERCLIP_CLI_INPUT = f"{PACKAGE_DIR}/paperclip_cli.py"
INPUTS = (
    "config/catalog/components.yml",
    "qualification/ci/ubuntu-24.04.yaml",
    "requirements.lock",
    "requirements.yml",
    "components/orchestration/paperclip/reporting/compose.yml",
    "components/orchestration/paperclip/cli/package.json",
    "components/orchestration/paperclip/cli/pnpm-lock.yaml",
    "components/orchestration/paperclip/cli/pnpm-workspace.yaml",
    PAPERCLIP_CLI_INPUT,
    "components/build/build.sh",
    "components/build/pins.env",
    "components/orchestration/paperclip/image/paperclip-managed.Dockerfile",
    "components/agent-runtime/hermes/image/hermes.Dockerfile",
    "components/agent-runtime/hermes/image/hermes-readiness.patch",
    "components/agent-runtime/hermes/image/hermes-served-runtime.patch",
    "components/agent-runtime/hermes/image/hermes-cache-tokens.patch",
    "components/agent-runtime/hermes/image/hermes-run-cost.patch",
    "components/agent-runtime/hermes/image/hermes-managed-profile.patch",
    "components/orchestration/paperclip/image/paperclip-readiness.patch",
    "components/orchestration/paperclip/image/paperclip-hermes-cache-reads.patch",
    "components/orchestration/paperclip/image/paperclip-hermes-served-model.patch",
    "components/orchestration/paperclip/image/paperclip-hermes-cache-writes.patch",
    "components/orchestration/paperclip/image/paperclip-managed-profile.patch",
    "components/orchestration/paperclip/image/paperclip-forgejo-access.patch",
    "components/orchestration/paperclip/image/paperclip-unblock-notification.patch",
    "components/orchestration/paperclip/image/paperclip-reporting-line.patch",
    "components/orchestration/paperclip/image/paperclip-workspace-handoff.patch",
)


def input_digest(source: Path) -> str:
    return digest_inputs(lambda path: (source / path).read_bytes())


def digest_inputs(
    read: Callable[[str], bytes], *, sandbox_directory: str = PACKAGE_DIR
) -> str:
    digest = hashlib.sha256()
    for path in INPUTS:
        if path == PAPERCLIP_CLI_INPUT:
            # The package move did not change the prepared Paperclip CLI build.
            content = read(f"{sandbox_directory}/paperclip_cli.py").replace(
                b"    from control_plane.sandbox.install import ROOT, run\n",
                b"    from sandbox.install import ROOT, run\n",
            )
        else:
            content = read(path)
        digest.update(hashlib.sha256(content).digest())
    return digest.hexdigest()


def fetch_source(spec: dict[str, Any], target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    run("git", "-C", str(target), "init", "-q")
    run(
        "git",
        "-C",
        str(target),
        "fetch",
        "--depth",
        "1",
        spec["source"],
        spec["revision"],
    )
    run("git", "-C", str(target), "checkout", "--detach", "FETCH_HEAD")


def manifests(python: Path = HOME / "venv/bin/python") -> tuple[dict[str, Any], str]:
    raw = run(
        str(python),
        "-c",
        "import json,yaml; print(json.dumps(["
        "yaml.safe_load(open('config/catalog/components.yml'))['stack_catalog'],"
        "yaml.safe_load(open('components/orchestration/paperclip/reporting/compose.yml'))"
        "['services']['reporting']['image']]))",
        capture=True,
    )
    specs, proxy = json.loads(raw)
    return specs, proxy


def image_id(ref: str) -> str:
    result = run(
        "docker", "image", "inspect", "--format", "{{.Id}}", ref, capture=True
    ).strip()
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", result):
        raise RuntimeError("Unexpected Docker image ID.")
    return result


def paperclip_runtime(spec: dict[str, Any], *, cached: bool = False) -> str:
    if not cached:
        run(
            "components/build/build.sh",
            "paperclip",
            "reporting-line",
            PAPERCLIP_RUNTIME_TAG,
        )
    expected = str(spec["sandbox_image_id"])
    actual = image_id(PAPERCLIP_RUNTIME_TAG)
    if actual != expected:
        raise RuntimeError(
            f"Campo Paperclip image is {actual}; the sandbox pin is {expected}."
        )
    return actual


def managed_hermes(*, cached: bool = False) -> str:
    if not cached:
        run("components/build/build.sh", "hermes", "managed", MANAGED_HERMES_TAG)
    return image_id(MANAGED_HERMES_TAG)


def standing_hermes() -> str:
    # The lead runs the same patched gateway as the team, so its runs report usage alike.
    run("components/build/build.sh", "hermes", "baseline", STANDING_HERMES_TAG)
    return image_id(STANDING_HERMES_TAG)


def main() -> None:
    require_guest()
    require_empty_disk(prepared=True)
    prepare_guest()
    specs, proxy = manifests()
    images = {
        specs["paperclip"]["database_image"],
        specs["forgejo"]["image"],
        specs["hermes"]["image"],
        *specs["zulip"]["images"].values(),
        proxy,
    }
    for image in sorted(images):
        run("docker", "pull", image)
    for name in ("paperclip", "zulip"):
        fetch_source(specs[name], PREPARED / name)
    metadata = {
        "inputs": input_digest(ROOT),
        "hermes_image": standing_hermes(),
        "managed_hermes_image": managed_hermes(),
        "paperclip_image": paperclip_runtime(specs["paperclip"]),
    }
    paperclip_cli.build(metadata["paperclip_image"], PREPARED / paperclip_cli.NAME)
    (PREPARED / "manifest.json").write_text(json.dumps(metadata) + "\n")
    print(json.dumps(metadata))


def seal() -> None:
    require_guest()
    require_empty_disk(prepared=True)
    if not (PREPARED / "manifest.json").is_file():
        raise RuntimeError("Prepare the cache before sealing this guest.")
    if (HOME / "instance-id").exists():
        raise RuntimeError("Seal a new builder before starting a Campo sandbox.")
    run("sudo", "cloud-init", "clean", "--logs", "--machine-id", "--seed")
    run(
        "sudo",
        "python3",
        "-c",
        "from pathlib import Path\n"
        "for p in (*Path('/etc/ssh').glob('ssh_host_*_key*'),"
        " Path('/home/campo.guest/.ssh/authorized_keys'),"
        " Path('/root/.ssh/authorized_keys')):\n"
        "    p.unlink(missing_ok=True)\n",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--seal", action="store_true", help="reset the builder's machine identity"
    )
    if parser.parse_args().seal:
        seal()
    else:
        main()
