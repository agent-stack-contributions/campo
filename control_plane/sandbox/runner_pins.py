"""The pinned catalog files and the image digests the Runner VM verifies.

Split out of `runner_vm.py` so that the module which launches the Runner VM
stays under the pylint module-length gate. Reading the pins, and re-deriving
the image digests from a saved archive, is self-contained: it needs the
settings loader and the release root, never the VM launch path.
"""

import hashlib
import json
import lzma
import re
import tarfile
import zlib
from pathlib import Path
from typing import Any

from control_plane.sandbox import settings
from control_plane.sandbox.release import ROOT

RUNNER_PIN = ROOT / "config/catalog/forgejo-runner.yml"
CHECK_PIN = ROOT / "config/catalog/check-image.yml"
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
IMAGE_REF = re.compile(r"[a-z0-9][a-z0-9._/-]{0,127}:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")


def runner_pin(pin_path: Path = RUNNER_PIN) -> dict[str, str]:
    pin = settings.read_yaml(pin_path)
    if not isinstance(pin, dict) or not isinstance(pin.get("forgejo_runner"), dict):
        raise ValueError(f"{pin_path} has no forgejo_runner pin.")
    value = pin["forgejo_runner"]
    if not re.fullmatch(r"[0-9a-f]{64}", str(value.get("sha256", ""))):
        raise ValueError(f"{pin_path} has no runner SHA-256.")
    return {key: str(item) for key, item in value.items()}


def pinned_check_image(pin_path: Path) -> str | None:
    """The catalog's check image ID, or None when the pin is not recorded yet."""
    if not pin_path.is_file():
        return None
    pin = settings.read_yaml(pin_path)
    return (
        str(pin.get("check_image", {}).get("image_id", ""))
        if isinstance(pin, dict)
        else None
    )


def check_image_id(requested: str, pin_path: Path) -> str:
    """Return the check image ID; a recorded catalog pin must match it."""
    if not IMAGE_ID.fullmatch(requested):
        raise ValueError("Use a full image ID such as sha256:<64 hex digits>.")
    recorded = pinned_check_image(pin_path)
    if recorded == "unbuilt":
        raise ValueError(
            f"Record the built check image ID in {pin_path.name}"
            " before starting a Runner VM."
        )
    if recorded is not None and recorded != requested:
        raise ValueError(f"The check image ID does not match {pin_path.name}.")
    return requested


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def archive_index(archive: Path) -> tuple[Any, Any]:
    """The Docker manifest and the OCI entries of a `docker save` archive."""
    try:
        with tarfile.open(archive) as bundle:
            member = bundle.extractfile("manifest.json")
            if member is None:
                raise ValueError(f"{archive} is not a docker save archive.")
            manifest = json.load(member)
            oci_file = (
                bundle.extractfile("index.json")
                if "index.json" in bundle.getnames()
                else None
            )
            oci = json.load(oci_file).get("manifests", []) if oci_file else []
    # A cut-off or damaged compressed archive raises these instead of TarError.
    except (EOFError, zlib.error, lzma.LZMAError) as error:
        raise ValueError(f"{archive} is incomplete or damaged: {error}") from error
    return manifest, oci


def image_tags(archive: Path, wanted: dict[str, str]) -> dict[str, str]:
    """Map each lane to the one tag the archive gives its pinned image ID."""
    manifest, oci = archive_index(archive)
    tags: dict[str, str] = {}
    for lane, image_id in wanted.items():
        digest = image_id.split(":", 1)[1]
        refs = [
            tag
            for entry in manifest
            if Path(str(entry.get("Config", ""))).name.removesuffix(".json") == digest
            for tag in entry.get("RepoTags") or []
        ] or [
            str(
                a.get("io.containerd.image.name")
                or a.get("org.opencontainers.image.ref.name", "")
            ).removeprefix("docker.io/library/")
            for m in oci
            if m.get("digest") == image_id
            for a in (m.get("annotations") or {},)
        ]
        if len(refs) != 1 or not IMAGE_REF.fullmatch(refs[0]):
            raise ValueError(
                f"{archive} must hold {image_id} under exactly one name:tag."
            )
        tags[lane] = refs[0]
    return tags


def payload(target: Path, binary: Path, pin: dict[str, str]) -> None:
    """Pack the verified runner binary as a raw read-only drive."""
    if sha256(binary) != pin["sha256"]:
        raise ValueError(
            f"{binary} does not match forgejo-runner {pin['version']} in the catalog."
        )
    with tarfile.open(target, "w", format=tarfile.USTAR_FORMAT) as bundle:
        info = bundle.gettarinfo(str(binary), arcname="forgejo-runner")
        info.mode, info.uid, info.gid, info.uname, info.gname = 0o755, 0, 0, "", ""
        with binary.open("rb") as stream:
            bundle.addfile(info, stream)
