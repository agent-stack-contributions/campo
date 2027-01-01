"""Build the connected host Hindsight variant without running render or apply."""

import argparse
import hashlib
import io
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

import yaml
from jinja2 import StrictUndefined, Template

from control_plane.catalog.pins import (
    REPO_ROOT,
    load_component_catalog,
    pinned_images,
    read_pins,
)


def _digest_prefix(image_ref: str) -> str:
    """Validate and extract the 12-char digest prefix from a pinned `sha256:` ref."""
    # components/build/pins.env stores CAMPO_HERMES_MANAGED_IMAGE as `sha256:<64 hex>`.
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_ref):
        raise ValueError(
            f"Expected CAMPO_HERMES_MANAGED_IMAGE as sha256:<64 hex>, got {image_ref!r}"
        )
    return image_ref[7:19]


RECIPE = REPO_ROOT / "components/agent-runtime/hermes/deploy"
SOURCE = "hindsight-integrations/hermes"
PINS = load_component_catalog()["hindsight"]
BASE = pinned_images()["hermes_managed"]
VARIANT = f"campo/hermes-hindsight:{_digest_prefix(read_pins()['CAMPO_HERMES_MANAGED_IMAGE'])}-{PINS['extension_revision'][:12]}"
WHEELS = {
    "hindsight_client-1.1.0-py3-none-any.whl": "7c25761b9731a6c322986479eb21987e221073b313dcac12b4cbf6c82d9ca2f2",
    "aiohttp_retry-2.9.1-py3-none-any.whl": "66d2759d1921838256a05a3f80ad7e724936f083e35be5abb5e16eed6be6dc54",
}


def stage_provider(checkout: Path, dest: Path) -> None:
    def git(*args: str) -> bytes:
        return subprocess.check_output(  # noqa: S603
            ["git", "--no-replace-objects", "-C", str(checkout), *args],  # noqa: S607
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
        )

    revision = PINS["extension_revision"]
    if git("rev-parse", "HEAD").decode().strip() != revision:
        raise ValueError("Expected the catalog Hindsight revision")
    if git("status", "--porcelain", "--ignored", "--untracked-files=all", "--", SOURCE):
        raise ValueError("Expected a clean Hermes provider checkout")
    # Export the commit, never the working tree or its private files.
    data = git("archive", f"{revision}:{SOURCE}")
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        if any(not (m.isfile() or m.isdir()) for m in archive):
            raise ValueError("Expected only regular provider files and directories")
        archive.extractall(dest, filter="data")
    # The data filter ignores directory modes. Docker keeps them under root
    # ownership, so the gateway user needs access even with a private umask.
    dest.chmod(0o755)
    for directory in dest.rglob("*/"):
        directory.chmod(0o755)
    manifest = yaml.safe_load((dest / "plugin.yaml").read_text())
    if (
        manifest.get("name") != "hindsight"
        or manifest.get("version") != PINS["hermes_provider_version"]
    ):
        raise ValueError("Unexpected Hindsight provider name or version")
    if not (dest / "__init__.py").is_file():
        raise ValueError("Missing Hindsight provider module")


def copy_verified(source: Path, dest: Path, digest: str) -> None:
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"Expected a regular file: {source.name}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, dest)
    # Match directory 0o755 so non-root build/runtime users can read staged files
    # even when the operator runs with a private 0o077 umask.
    dest.chmod(0o644)
    with dest.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise ValueError(f"Wrong hash for {source.name}")


def stage_inputs(
    context: Path, checkout: Path, wheels: Path, archives: list[Path]
) -> None:
    stage_provider(checkout, context / "hindsight")
    for name, digest in WHEELS.items():
        copy_verified(wheels / name, context / name, digest)
    # Keep the pnpm check from the recipe even without archives. An empty cache makes
    # a missing tool fail at build time instead of during the first boot.
    cache = context / "tool-cache"
    cache.mkdir()
    cache.chmod(0o755)
    for archive in archives:
        entry = archive.parent.name
        if (
            not re.fullmatch(r"fetch-[0-9a-f]{64}", entry)
            or archive.parent.is_symlink()
        ):
            raise ValueError("Expected a pnpm archive under fetch-<sha256>")
        copy_verified(archive, cache / entry / archive.name, entry[6:])
        (cache / entry).chmod(0o755)


def dockerfile(base: str) -> str:
    template = RECIPE / "templates/hermes-memory.Dockerfile.j2"
    rendered: str = Template(template.read_text(), undefined=StrictUndefined).render(
        component_hermes_memory_base=base,
        component={"value": {"hindsight_tool_cache": True}},
    )
    return rendered


def docker(*args: str) -> None:
    subprocess.run(["docker", *args], check=True)  # noqa: S603, S607


def build(context: Path) -> None:
    # Docker tag requires the pinned digest locally. Do not let FROM resolve a remote digest.
    local = "campo/hermes-local:" + secrets.token_hex(12)
    (context / "Dockerfile").write_text(dockerfile(local))
    docker("image", "tag", BASE, local)
    try:
        docker(
            "build", "--pull=false", "--network=none", "--tag", VARIANT, str(context)
        )
    finally:
        docker("image", "rm", local)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path)
    parser.add_argument("wheelhouse", type=Path)
    parser.add_argument("--pnpm-archive", type=Path, action="append", default=[])
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        context = Path(directory)
        stage_inputs(context, args.checkout, args.wheelhouse, args.pnpm_archive)
        build(context)
    print(VARIANT)


if __name__ == "__main__":
    main()
