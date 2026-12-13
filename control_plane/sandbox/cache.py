"""Preload a disposable guest before it has any service data or credentials."""

import argparse
import hashlib
import json
import re
from collections.abc import Callable
from pathlib import Path
from subprocess import CalledProcessError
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
BUILD_DIR = Path("components/build")
PATCH_SERIES = (
    "components/agent-runtime/hermes/image/series",
    "components/orchestration/paperclip/image/series",
)
IMAGE_RECIPES = {
    "paperclip-reporting-line": (
        PATCH_SERIES[1],
        "paperclip-managed.Dockerfile",
        "reporting-line",
    ),
    "hermes-standing": (PATCH_SERIES[0], "hermes.Dockerfile", "baseline"),
    "hermes-managed": (PATCH_SERIES[0], "hermes.Dockerfile", "managed"),
}
# Every pins.env key consumed by build.sh and the image's Dockerfile for each family
# (plus SOURCE_DATE_EPOCH). Output digests and other families' pins stay out so
# unrelated changes never invalidate an image input digest.
IMAGE_BUILD_PINS = {
    "paperclip": (
        "PAPERCLIP_BASE_IMAGE",
        "PAPERCLIP_SOURCE",
        "PAPERCLIP_BASE_REVISION",
    ),
    "hermes": (
        "HERMES_BASE_IMAGE",
        "HERMES_SOURCE",
        "HERMES_BASE_REVISION",
        "HERMES_ADAPTER_SOURCE",
        "HERMES_ADAPTER_REVISION",
        "HERMES_OTEL_SOURCE",
        "HERMES_OTEL_REVISION",
        "HERMES_OTEL_TAG",
        "CLAUDE_CODE_URL",
        "CLAUDE_CODE_SHA256",
        "CLAUDE_PLUGIN_ARCHIVE",
        "CLAUDE_PLUGIN_SHA256",
        "CLAUDE_PLUGIN_REVISION",
    ),
}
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
)

# Keep the old bundle keys when the host reads a revision from before the series files.
LEGACY_PATCH_INPUTS = (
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


def patch_entries(series: bytes) -> list[list[str]]:
    return [
        line.split()
        for line in series.decode().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def build_pins(root: Path) -> dict[str, str]:
    """Read the literal assignments shared with the shell build, without running it."""
    pins: dict[str, str] = {}
    for line in (root / BUILD_DIR / "pins.env").read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, value = line.split("=", 1)
        if key in pins or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise ValueError(f"Invalid or repeated build pin: {key}")
        pins[key] = value
    return pins


def image_pin_key(name: str, suffix: str) -> str:
    return f"CAMPO_{name.upper().replace('-', '_')}_{suffix}"


def image_input_digest(name: str, root: Path) -> str:
    series_name, dockerfile, variant = IMAGE_RECIPES[name]
    series = Path(series_name)
    entries = (root / series).read_bytes()
    paths = [BUILD_DIR / "build.sh", series.with_name(dockerfile), series]
    paths.extend(
        series.with_name(patch)
        for patch, *variants in patch_entries(entries)
        if variant in variants
    )
    pins = build_pins(root)
    keys = (*IMAGE_BUILD_PINS[name.split("-", 1)[0]], "SOURCE_DATE_EPOCH")
    # Separate the variants and frame each file hash. Output pins cannot feed back
    # into the input digest, and unrelated images do not share their build pins.
    manifest = {
        "image": name,
        "pins": {key: pins[key] for key in keys},
        "files": [
            (path.as_posix(), hashlib.sha256((root / path).read_bytes()).hexdigest())
            for path in paths
        ],
    }
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()


def input_digest(source: Path) -> str:
    return digest_inputs(lambda path: (source / path).read_bytes())


def digest_inputs(
    read: Callable[[str], bytes],
    *,
    sandbox_directory: str = PACKAGE_DIR,
    legacy_patch_inputs: bool = False,
) -> str:
    digest = hashlib.sha256()
    for path in INPUTS + (LEGACY_PATCH_INPUTS if legacy_patch_inputs else PATCH_SERIES):
        if path == PAPERCLIP_CLI_INPUT:
            # The package move did not change the prepared Paperclip CLI build.
            content = read(f"{sandbox_directory}/paperclip_cli.py").replace(
                b"    from control_plane.sandbox.install import ROOT, run\n",
                b"    from sandbox.install import ROOT, run\n",
            )
        else:
            content = read(path)
        digest.update(hashlib.sha256(content).digest())
        if path in PATCH_SERIES:
            for patch, *_ in patch_entries(content):
                patch_path = str(Path(path).with_name(patch))
                digest.update(hashlib.sha256(read(patch_path)).digest())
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


def checked_image_id(result: object) -> str:
    if not isinstance(result, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", result):
        raise RuntimeError("Unexpected Docker image ID.")
    return result


def inspect_image(ref: str, template: str) -> str:
    return run(
        "docker", "image", "inspect", "--format", template, ref, capture=True
    ).strip()


def image_id(ref: str) -> str:
    return checked_image_id(inspect_image(ref, "{{.Id}}"))


def local_image_id(ref: str, *, labels: dict[str, str] | None = None) -> str | None:
    # Read the ID and labels together so a changed tag cannot mix two images.
    template = "{{.Id}}" if labels is None else "{{.Id}} {{json .Config.Labels}}"
    try:
        result = inspect_image(ref, template)
    except CalledProcessError as error:
        # A missing tag is normal on first install. Other Docker errors must surface.
        if (error.stderr or "").strip().endswith(f"No such image: {ref}"):
            return None
        raise
    if labels is None:
        return checked_image_id(result)
    identity, _, raw_labels = result.partition(" ")
    image = checked_image_id(identity)
    actual = json.loads(raw_labels)
    if isinstance(actual, dict) and all(
        actual.get(key) == value for key, value in labels.items()
    ):
        return image
    return None


def paperclip_runtime(*, cached: bool = False) -> str:
    expected = checked_image_id(
        build_pins(ROOT)["CAMPO_PAPERCLIP_REPORTING_LINE_IMAGE"]
    )
    if not cached:
        if local_image_id(PAPERCLIP_RUNTIME_TAG) == expected:
            print("Paperclip image matches pin; reusing", flush=True)
            return expected
        run(
            "components/build/build.sh",
            "paperclip",
            "reporting-line",
            PAPERCLIP_RUNTIME_TAG,
        )
    actual = image_id(PAPERCLIP_RUNTIME_TAG)
    if actual != expected:
        raise RuntimeError(
            f"Campo Paperclip image is {actual}; the sandbox pin is {expected}."
        )
    return actual


def managed_hermes(*, cached: bool = False) -> str:
    return hermes_image("managed", MANAGED_HERMES_TAG, cached=cached)


def hermes_image(variant: str, tag: str, *, cached: bool = False) -> str:
    name = "hermes-standing" if variant == "baseline" else "hermes-managed"
    expected = build_pins(ROOT)[image_pin_key(name, "INPUTS")]
    if image_input_digest(name, ROOT) != expected:
        raise RuntimeError(f"Hermes {variant} build inputs do not match pins.env.")
    labels = {"org.campo.inputs": expected, "org.campo.variant": variant}
    if actual := local_image_id(tag, labels=labels):
        print(f"Hermes {variant} image matches build inputs; reusing", flush=True)
        return actual
    # A prepared install may have no network for a build. Refuse a bad image instead.
    if not cached:
        run("components/build/build.sh", "hermes", variant, tag)
        if actual := local_image_id(tag, labels=labels):
            return actual
    raise RuntimeError(
        f"Hermes {variant} image does not match the pinned build inputs."
    )


def standing_hermes(*, cached: bool = False) -> str:
    # The lead runs the same patched gateway as the team, so its runs report usage alike.
    return hermes_image("baseline", STANDING_HERMES_TAG, cached=cached)


def verify_prepared_hermes(expected: str | None) -> None:
    # The receipt binds the checked tag to the image that the lead will start.
    if expected is not None and standing_hermes(cached=True) != expected:
        raise RuntimeError("Prepared Hermes does not match the builder manifest.")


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
        "paperclip_image": paperclip_runtime(),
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
