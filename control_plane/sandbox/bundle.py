"""Export or admit release inputs built in an empty, connected Lima builder."""

import argparse
import json
import os
import re
import shutil
import tarfile
from pathlib import Path
from typing import Any

from control_plane.sandbox import cache, install, paperclip_cli
from control_plane.sandbox.cache import image_id

GIB = 1024**3
# INT-029 measured a 22.4 GB reservation for a roughly 7.47 GB download,
# while the update needed about 9.47 GB: one extraction-sized copy plus 2 GiB
# for installed files and filesystem/metadata overhead. The uploaded tar is
# already on disk and is removed after extraction. Before the download, also
# reserve the archive itself. Round the pre-build download estimate up to 8 GiB;
# the post-upload check uses the actual archive size. Before changing either
# value, repeat the INT-029 measurement and test a cached archive in a live guest;
# the rounded download estimate is not a measured upper bound.
UPDATE_HEADROOM = 2 * GIB
PREBUILD_DOWNLOAD = 8 * GIB


def required_space(download: int) -> int:
    """Free bytes an update needs after its uploaded archive is present."""
    return download + UPDATE_HEADROOM


def prebuild_required_space(download: int) -> int:
    """Free bytes needed before the update archive has been downloaded."""
    return download + required_space(download)


def require_space(free: int, required: int) -> None:
    """Refuse an update when the guest cannot fit the required bytes."""
    if free < required:
        raise RuntimeError(
            "Not enough free disk space in the sandbox to unpack the upgrade bundle. "
            f"At least {required:,} bytes are needed, but {free:,} bytes are free. "
            "Free up space or enlarge the sandbox disk, then retry the upgrade."
        )


def check_free_space(directory: Path, required: int) -> None:
    """Refuse an update before extraction when the guest cannot fit it."""
    require_space(shutil.disk_usage(directory).free, required)


def tools_for(source: Path) -> Path:
    staged = source.parent / "inputs"
    return staged if (staged / "venv/bin/ansible-playbook").is_file() else install.HOME


def image_refs(specs: dict[str, Any], proxy: str) -> set[str]:
    return {
        specs["paperclip"]["database_image"],
        specs["forgejo"]["image"],
        *specs["zulip"]["images"].values(),
        proxy,
    }


def alias(ref: str) -> str:
    if not re.fullmatch(r".+@sha256:[a-f0-9]{64}", ref):
        raise RuntimeError("Offline images must be pinned by a registry digest.")
    return "campo-offline/" + ref.split("@sha256:")[1] + ":pinned"


def read_manifest(path: Path) -> dict[str, Any]:
    metadata: dict[str, Any] = json.loads(path.read_text())
    if not metadata.get("managed_hermes_image"):
        raise RuntimeError(
            "This offline dependency bundle predates managed Hermes. "
            "Rebuild it for the target Campo revision."
        )
    return metadata


def export(destination: Path) -> None:
    install.require_guest()
    install.require_empty_disk(prepared=True)
    metadata = read_manifest(cache.PREPARED / "manifest.json")
    if metadata["inputs"] != cache.input_digest(install.ROOT):
        raise RuntimeError(
            "Prepare the builder from the exact target before exporting."
        )
    directory = cache.PREPARED / "bundle"
    directory.mkdir(exist_ok=True)
    wheels = directory / "wheels"
    wheels.mkdir(exist_ok=True)
    install.run(
        str(install.HOME / "venv/bin/pip"),
        "download",
        "--only-binary=:all:",
        "--require-hashes",
        "-r",
        "requirements.lock",
        "--dest",
        str(wheels),
    )
    specs, proxy = cache.manifests()
    images = {}
    for ref in sorted(image_refs(specs, proxy)):
        install.run("docker", "tag", ref, alias(ref))
        images[ref] = image_id(ref)
    runtime = cache.STANDING_HERMES_TAG
    if cache.managed_hermes(cached=True) != metadata["managed_hermes_image"]:
        raise RuntimeError(
            "Prepared managed Hermes does not match the builder manifest."
        )
    if cache.standing_hermes(cached=True) != metadata["hermes_image"]:
        raise RuntimeError(
            "Prepared Hermes runtime does not match the builder manifest."
        )
    if (
        cache.paperclip_runtime(cached=True, receipt_id=metadata["paperclip_image"])
        != metadata["paperclip_image"]
    ):
        raise RuntimeError(
            "Prepared Paperclip runtime does not match the builder manifest."
        )
    archive = directory / "images.tar"
    install.run(
        "docker",
        "image",
        "save",
        "-o",
        str(archive),
        runtime,
        cache.PAPERCLIP_RUNTIME_TAG,
        cache.MANAGED_HERMES_TAG,
        *sorted({alias(ref) for ref in images}),
    )
    manifest = directory / "manifest.json"
    manifest.write_text(json.dumps(metadata | {"images": images}) + "\n")
    with tarfile.open(destination, "w") as output:
        for name, path in {
            "manifest.json": manifest,
            "images.tar": archive,
            "wheels": wheels,
            "collections": install.HOME / "collections",
            "paperclip": cache.PREPARED / "paperclip",
            paperclip_cli.NAME: cache.PREPARED / paperclip_cli.NAME,
            "zulip": cache.PREPARED / "zulip",
        }.items():
            output.add(path, arcname=name)
    archive.unlink()


def reuse(directory: Path, previous: Path) -> bool:
    stage = directory / "inputs"
    expected = cache.input_digest(install.ROOT)
    for candidate in (stage, previous):
        if not (candidate / ".admitted").is_file():
            continue
        manifest = json.loads((candidate / "manifest.json").read_text())
        if manifest["inputs"] != expected or not manifest.get("managed_hermes_image"):
            continue
        if candidate != stage:
            if stage.exists():
                return False
            stage.symlink_to(candidate.resolve(), target_is_directory=True)
        return True
    return False


def prepare_inputs(directory: Path, stage: Path) -> None:
    if stage.is_symlink():
        stage.unlink()
    elif stage.exists():
        shutil.rmtree(stage)
    temporary = directory / "inputs.tmp"
    if temporary.exists():
        shutil.rmtree(temporary)
    uploaded = directory / "inputs.tar"
    required = required_space(uploaded.stat().st_size)
    check_free_space(directory, required)
    temporary.mkdir(mode=0o700)
    with tarfile.open(uploaded) as archive:
        archive.extractall(temporary, filter="data")
    temporary.replace(stage)
    uploaded.unlink()


def admit(directory: Path) -> tuple[dict[str, Any], Path, dict[str, Any], str]:
    stage = directory / "inputs"
    admitted = (stage / ".admitted").is_file()
    if not admitted:
        prepare_inputs(directory, stage)
    metadata = read_manifest(stage / "manifest.json")
    if metadata["inputs"] != cache.input_digest(install.ROOT):
        raise RuntimeError(
            "Offline dependency bundle does not match the target release pins."
        )
    interpreter = stage / "venv/bin/python"
    if not admitted:
        install.run("python3", "-m", "venv", str(stage / "venv"))
        install.run(
            str(interpreter),
            "-m",
            "pip",
            "install",
            "--no-index",
            "--require-hashes",
            "--find-links",
            str(stage / "wheels"),
            "-r",
            "requirements.lock",
        )
    specs, proxy = cache.manifests(interpreter)
    validate_sources(stage, specs)
    paperclip_cli.validate(stage / paperclip_cli.NAME)
    refs = image_refs(specs, proxy)
    if set(metadata["images"]) != refs:
        raise RuntimeError("Offline archive does not cover the pinned service images.")
    if not admitted:
        images = stage / "images.tar"
        install.run("docker", "image", "load", "-i", str(images))
        images.unlink()
    for ref in refs:
        if image_id(alias(ref)) != metadata["images"][ref]:
            raise RuntimeError(
                "Loaded image does not match the offline builder receipt."
            )
    validate_runtimes(metadata)
    if not admitted:
        (stage / ".admitted").touch()
    else:
        (directory / "inputs.tar").unlink(missing_ok=True)
    return metadata, stage, specs, proxy


def validate_runtimes(metadata: dict[str, Any]) -> None:
    if cache.standing_hermes(cached=True) != metadata["hermes_image"]:
        raise RuntimeError(
            "Loaded standing Hermes does not match the builder manifest."
        )
    if cache.managed_hermes(cached=True) != metadata["managed_hermes_image"]:
        raise RuntimeError("Loaded managed Hermes does not match the builder manifest.")
    if (
        cache.paperclip_runtime(cached=True, receipt_id=metadata["paperclip_image"])
        != metadata["paperclip_image"]
    ):
        raise RuntimeError(
            "Loaded Paperclip runtime does not match the builder manifest."
        )


def validate_sources(stage: Path, specs: dict[str, Any]) -> None:
    for name in ("paperclip", "zulip"):
        source = stage / name
        head = install.run(
            "git", "-C", str(source), "rev-parse", "HEAD", capture=True
        ).strip()
        dirty = install.run(
            "git",
            "-C",
            str(source),
            "status",
            "--porcelain",
            "--untracked-files=no",
            capture=True,
        )
        if head != specs[name]["revision"] or dirty:
            raise RuntimeError(
                f"Offline {name} checkout does not match its pinned revision."
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    os.umask(0o077)
    export(parser.parse_args().output)
