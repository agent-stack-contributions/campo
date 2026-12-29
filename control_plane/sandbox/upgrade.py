"""Prepare an upgrade without giving the work VM Internet access."""

import hashlib
import subprocess
from pathlib import Path
from shutil import rmtree
from tempfile import NamedTemporaryFile, mkdtemp
from typing import TYPE_CHECKING, Any

from control_plane.sandbox import bundle, cache, settings
from control_plane.sandbox.release import GUEST, entrypoint, revision_directory
from control_plane.sandbox.vm import SandboxVM, command, lima_config

if TYPE_CHECKING:
    from control_plane.sandbox.cli import Sandbox


def inputs(lab: "Sandbox", target: dict[str, Any]) -> Path | None:
    """Stage the target's pinned inputs; return the host bundle uploaded, if any."""
    revision = target["revision"]
    try:
        package_directory = revision_directory(revision, "upgrade")
    except (FileNotFoundError, subprocess.CalledProcessError) as error:
        raise RuntimeError(
            "Select a Campo revision that supports automatic sandbox upgrades."
        ) from error
    lab.boot(lab.read())
    lab.stage_source(target)
    if lab.manage(target, "reuse-inputs", capture=True).strip() != b"ready":
        fingerprint = cache.digest_inputs(
            lambda path: command(["git", "show", f"{revision}:{path}"], capture=True),
            sandbox_directory=package_directory,
        )
        directory = lab.state.parent / "bundles"
        directory.mkdir(mode=0o700, exist_ok=True)
        archive = directory / f"{fingerprint}.tar"
        # Refuse before the disposable builder starts. A cached archive gives
        # the exact size; otherwise use the rounded INT-029 estimate.
        required = (
            bundle.prebuild_required_space(archive.stat().st_size)
            if archive.is_file()
            else bundle.prebuild_required_space(bundle.PREBUILD_DOWNLOAD)
        )
        # Use df rather than a new guest helper so older target revisions can
        # still be upgraded. The target source is staged above.
        free = int(
            lab.guest(
                "df",
                "-B1",
                "--output=avail",
                str(Path(lab.source(target)).parent),
                capture=True,
            ).splitlines()[-1]
        )
        bundle.require_space(free, required)
        if not archive.is_file():
            print("Preparing pinned dependencies in a separate Lima VM.", flush=True)
            build_bundle(lab, revision, archive)
        else:
            print("Using cached upgrade dependencies.", flush=True)
        lab.upload_bundle(target, archive)
    else:
        archive = None
    lab.manage(target, "preflight")
    return archive


def prepare_update(
    lab: "Sandbox", target: dict[str, Any], journal: dict[str, Any]
) -> None:
    """Stage release inputs before stopping the sandbox or retiring its Runner."""
    old = lab.read()
    if journal["mode"] == "upgrade":
        archive = inputs(lab, target)
        if archive:
            journal["bundle"] = str(archive)
    else:
        lab.boot(old)


def prepare_dependencies(
    builder: SandboxVM, revision: str, archive: Path, argv: list[str]
) -> None:
    # The builder is deleted after every upgrade. Keep the small collection
    # archives on the host even when unrelated image pins change.
    pins = command(["git", "show", f"{revision}:requirements.yml"], capture=True)
    key = hashlib.sha256(pins).hexdigest()
    local = archive.parent / f"collections-{key}.tar"
    cache = f"{GUEST}/collection-archives"
    remote = f"{cache}/{key}"
    if local.is_file():
        builder.guest("mkdir", "-p", remote, data=b"")
        try:
            builder.guest("tar", "-xf", "-", "-C", remote, data=local.read_bytes())
        except subprocess.CalledProcessError:
            builder.guest("rm", "-rf", cache, data=b"")
    builder.guest(*argv, data=b"")
    # Older target releases do not create this directory.
    if (
        b"collection-archives"
        in builder.guest("ls", "-A", GUEST, capture=True).splitlines()
    ):
        data = builder.guest("tar", "-cf", "-", "-C", remote, ".", capture=True)
        # Stage beside local in archive.parent so Path.replace stays on one
        # filesystem and never fails with EXDEV across mounts.
        saved: Path | None = None
        try:
            with NamedTemporaryFile(
                prefix=".collections-",
                suffix=".tmp",
                dir=archive.parent,
                delete=False,
            ) as temp:
                saved = Path(temp.name)
                temp.write(data)
            saved.replace(local)
        except BaseException:
            if saved is not None:
                saved.unlink(missing_ok=True)
            raise


def build_bundle(lab: "Sandbox", revision: str, archive: Path) -> None:
    root = Path(mkdtemp(prefix="build-", dir=lab.state.parent))
    builder = SandboxVM(lab.lima, root, "builder", lima_home=root / "vm")
    template = root / "builder.yaml"
    source = f"{GUEST}/source"
    remote_archive = f"{GUEST}/upgrade-inputs.tar"
    temporary = archive.with_suffix(".tmp")
    try:
        pinned_template = command(
            ["git", "show", f"{revision}:qualification/ci/ubuntu-24.04.yaml"],
            capture=True,
        ).decode()
        template.write_text(
            lima_config({}, vm=settings.DEFAULT_VM, template=pinned_template)
        )
        builder.run(
            "start",
            "--tty=false",
            "--arch=x86_64",
            "--name",
            builder.name,
            str(template),
        )
        # The temporary dependency-builder VM never runs Paperclip, so power off cleanly
        # without attempting a Paperclip drain (which fails before the fresh docker-group login).
        builder.poweroff()
        builder.run("start", "--tty=false", builder.name)
        builder.guest("mkdir", "-p", source, data=b"")
        code = command(["git", "archive", revision], capture=True)
        builder.guest("tar", "-xf", "-", "-C", source, data=code)
        argv = entrypoint(source, "cache")
        # Older target releases ignore this setting and build as before.
        argv.insert(1, f"CAMPO_IMAGE_SOURCE={lab.image_source}")
        prepare_dependencies(builder, revision, archive, argv)
        builder.guest(*entrypoint(source, "bundle", remote_archive), data=b"")
        with temporary.open("wb") as output:
            command(
                [
                    "env",
                    f"LIMA_HOME={builder.lima_home}",
                    builder.lima,
                    "shell",
                    "--workdir=/tmp",
                    builder.name,
                    "cat",
                    remote_archive,
                ],
                output=output,
                data=b"",
            )
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    finally:
        try:
            if (root / "vm/builder/lima.yaml").is_file():
                status = builder.instance_status()
                if status == "Running":
                    builder.poweroff()
                # No force: Lima must refuse to delete a VM that is still live.
                builder.run("delete", builder.name)
            rmtree(root)
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            temporary.unlink(missing_ok=True)
            raise RuntimeError(
                f"Could not clean up the builder at {root}: {error}"
            ) from error
    temporary.replace(archive)


def check_legacy(previous: dict[str, Any], desired: dict[str, Any]) -> None:
    if (
        previous.get("model") != desired.get("model")
        or previous.get("packages") != desired.get("packages")
        or previous.get("internet_access") != desired.get("internet_access")
        or previous.get("network_zones") != desired.get("network_zones")
        or previous.get("worker_parking") != desired.get("worker_parking")
        or previous.get("worker_limits") != desired.get("worker_limits")
        or previous.get("compute") != desired.get("compute")
        or previous.get("experiments") != desired.get("experiments")
        or previous.get("project_tools")
        or desired.get("project_tools")
    ):
        raise RuntimeError(
            "Upgrade this legacy VM before changing its model, package, hosted tool "
            "or internet access settings."
        )
