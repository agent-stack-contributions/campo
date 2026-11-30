"""Prepare an upgrade without giving the work VM Internet access."""

import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

from sandbox import cache, settings

if TYPE_CHECKING:
    from sandbox.cli import Sandbox


def inputs(lab: "Sandbox", target: dict[str, Any]) -> None:
    from sandbox.cli import command

    revision = target["revision"]
    try:
        command(["git", "cat-file", "-e", f"{revision}:sandbox/upgrade.py"])
    except subprocess.CalledProcessError as error:
        raise RuntimeError(
            "Select a Campo revision that supports automatic sandbox upgrades."
        ) from error
    lab.boot(lab.read())
    lab.stage_source(target)
    if lab.manage(target, "reuse-inputs", capture=True).strip() != b"ready":
        fingerprint = cache.digest_inputs(
            lambda path: command(["git", "show", f"{revision}:{path}"], capture=True)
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
    lab.manage(target, "preflight")


def build_bundle(lab: "Sandbox", revision: str, archive: Path) -> None:
    from sandbox.cli import GUEST, command, lima_config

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
            env = ["env", f"CAMPO_GUEST_HOME={GUEST}", f"PYTHONPATH={source}"]
            command([*shell, *env, "python3", "-m", "sandbox.cache"], data=b"")
            command(
                [*shell, *env, "python3", "-m", "sandbox.bundle", remote_archive],
                data=b"",
            )
            with temporary.open("wb") as output:
                command([*shell, "cat", remote_archive], output=output, data=b"")
            temporary.replace(archive)
        finally:
            temporary.unlink(missing_ok=True)
            if (root / "vm/builder/lima.yaml").is_file():
                command([*lima, "delete", "--force", "builder"])
