"""Prepare an upgrade without giving the work VM Internet access."""

import hashlib
import json
import subprocess
from pathlib import Path
from shutil import rmtree
from tempfile import mkdtemp
from typing import TYPE_CHECKING, Any

from ruamel.yaml import YAML

from control_plane.sandbox import cache, settings
from control_plane.sandbox.release import GUEST, entrypoint, revision_directory
from control_plane.sandbox.vm import SandboxVM, command, lima_config

if TYPE_CHECKING:
    from control_plane.sandbox.cli import Sandbox

PREVIOUS_UBUNTU_BOOTSTRAP = (
    "af60c73bb57f7c5ad3cb5d8c121ba87b94fd46342ed94a2a2283347580390c57"
)


def refresh_bootstrap(lab: SandboxVM, template: Path) -> None:
    """Replace the old stock script before waking a stopped offline guest."""
    definition = lab.state.parent / "vm" / lab.name / "lima.yaml"
    if not definition.is_file():
        return
    yaml = YAML(typ="safe")
    current = yaml.load(definition).get("provision") or []
    for index, provision in enumerate(current):
        body = provision.get("script", "")
        if hashlib.sha256(body.encode()).hexdigest() != PREVIOUS_UBUNTU_BOOTSTRAP:
            continue
        fixed = yaml.load(template)["provision"][0]["script"]
        lab.run(
            "edit",
            "--tty=false",
            "--set",
            f".provision[{index}].script = {json.dumps(fixed)}",
            lab.name,
        )
        return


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
        series = command(
            ["git", "ls-tree", "--name-only", revision, "--", *cache.PATCH_SERIES],
            capture=True,
        )
        fingerprint = cache.digest_inputs(
            lambda path: command(["git", "show", f"{revision}:{path}"], capture=True),
            sandbox_directory=package_directory,
            legacy_patch_inputs=not series,
        )
        directory = lab.state.parent / "bundles"
        directory.mkdir(mode=0o700, exist_ok=True)
        archive = directory / f"{fingerprint}.tar"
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


def build_bundle(lab: "Sandbox", revision: str, archive: Path) -> None:
    root = Path(mkdtemp(prefix="build-", dir=lab.state.parent))
    builder = SandboxVM(lab.lima, root, "builder", lima_home=root / "vm")
    builder.drain_options = lab.drain_options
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
        builder.shutdown_for_snapshot()
        builder.run("start", "--tty=false", builder.name)
        builder.guest("mkdir", "-p", source, data=b"")
        code = command(["git", "archive", revision], capture=True)
        builder.guest("tar", "-xf", "-", "-C", source, data=code)
        argv = entrypoint(source, "cache")
        # Older target releases ignore this setting and build as before.
        argv.insert(1, f"CAMPO_IMAGE_SOURCE={lab.image_source}")
        builder.guest(*argv, data=b"")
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
                    builder.shutdown_for_snapshot()
                # No force: Lima must refuse to delete a VM that is still live.
                builder.run("delete", builder.name)
            rmtree(root)
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            temporary.unlink(missing_ok=True)
            raise RuntimeError(
                f"Could not clean up the builder at {root}: {error}"
            ) from error
    temporary.replace(archive)
