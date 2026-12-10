"""Prepare an upgrade without giving the work VM Internet access."""

import hashlib
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

from ruamel.yaml import YAML

from control_plane.sandbox import cache, settings
from control_plane.sandbox.release import GUEST, entrypoint, revision_directory

if TYPE_CHECKING:
    from control_plane.sandbox.cli import Sandbox

PREVIOUS_UBUNTU_BOOTSTRAP = (
    "af60c73bb57f7c5ad3cb5d8c121ba87b94fd46342ed94a2a2283347580390c57"
)


def refresh_bootstrap(lab: "Sandbox", template: Path) -> None:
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
    from control_plane.sandbox.cli import command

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
    from control_plane.sandbox.cli import command, lima_config

    with TemporaryDirectory(prefix="build-", dir=lab.state.parent) as directory:
        root = Path(directory)
        template = root / "builder.yaml"
        pinned_template = command(
            ["git", "show", f"{revision}:qualification/ci/ubuntu-24.04.yaml"],
            capture=True,
        ).decode()
        template.write_text(
            lima_config({}, vm=settings.DEFAULT_VM, template=pinned_template)
        )
        lima = ["env", f"LIMA_HOME={root / 'vm'}", lab.lima]
        shell = [*lima, "shell", "--workdir=/tmp", "builder"]
        source = f"{GUEST}/source"
        remote_archive = f"{GUEST}/upgrade-inputs.tar"
        temporary = archive.with_suffix(".tmp")
        try:
            command(
                [
                    *lima,
                    "start",
                    "--tty=false",
                    "--arch=x86_64",
                    "--name",
                    "builder",
                    str(template),
                ]
            )
            command([*lima, "stop", "builder"])
            command([*lima, "start", "--tty=false", "builder"])
            command([*shell, "mkdir", "-p", source], data=b"")
            code = command(["git", "archive", revision], capture=True)
            command([*shell, "tar", "-xf", "-", "-C", source], data=code)
            command([*shell, *entrypoint(source, "cache")], data=b"")
            command(
                [*shell, *entrypoint(source, "bundle", remote_archive)],
                data=b"",
            )
            with temporary.open("wb") as output:
                command([*shell, "cat", remote_archive], output=output, data=b"")
            temporary.replace(archive)
        finally:
            temporary.unlink(missing_ok=True)
            if (root / "vm/builder/lima.yaml").is_file():
                command([*lima, "delete", "--force", "builder"])
