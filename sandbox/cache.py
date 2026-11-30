"""Preload a disposable guest before it has any service data or credentials."""

import argparse
import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sandbox.install import (
    HOME,
    ROOT,
    prepare_guest,
    require_empty_disk,
    require_guest,
    run,
)

PREPARED = HOME / "prepared"
INPUTS = (
    "catalog/components.yml",
    "qualification/ci/ubuntu-24.04.yaml",
    "requirements.lock",
    "requirements.yml",
    "ansible/roles/component/templates/hermes.Dockerfile.j2",
    "recipes/paperclip-reporting/compose.yml",
)


def input_digest(source: Path) -> str:
    return digest_inputs(lambda path: (source / path).read_bytes())


def digest_inputs(read: Callable[[str], bytes]) -> str:
    digest = hashlib.sha256()
    for path in INPUTS:
        digest.update(hashlib.sha256(read(path)).digest())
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
        "yaml.safe_load(open('catalog/components.yml'))['stack_catalog'],"
        "yaml.safe_load(open('recipes/paperclip-reporting/compose.yml'))"
        "['services']['reporting']['image']]))",
        capture=True,
    )
    specs, proxy = json.loads(raw)
    return specs, proxy


def build_hermes(spec: dict[str, Any]) -> str:
    context = PREPARED / "hermes"
    python = HOME / "venv/bin/python"
    recipe = "ansible/roles/component/templates/hermes.Dockerfile.j2"
    dockerfile = run(
        str(python),
        "-c",
        "import sys; from pathlib import Path; from jinja2 import Template;"
        "print(Template(Path(sys.argv[1]).read_text()).render("
        "component_spec={'image':sys.argv[2]},"
        "component_hermes_runtime_uid=1000,component_hermes_runtime_gid=1000))",
        recipe,
        spec["image"],
        capture=True,
    )
    tag = "campo-prepared/hermes:local"
    run("docker", "build", "--tag", tag, "--file", "-", str(context), data=dockerfile)
    return run(
        "docker", "image", "inspect", "--format", "{{.Id}}", tag, capture=True
    ).strip()


def main() -> None:
    require_guest()
    require_empty_disk(prepared=True)
    prepare_guest()
    specs, proxy = manifests()
    images = {
        specs["paperclip"]["image"],
        specs["paperclip"]["database_image"],
        specs["forgejo"]["image"],
        specs["hermes"]["image"],
        *specs["zulip"]["images"].values(),
        proxy,
    }
    for image in sorted(images):
        run("docker", "pull", image)
    for name in ("paperclip", "zulip", "hermes"):
        fetch_source(specs[name], PREPARED / name)
    metadata = {
        "inputs": input_digest(ROOT),
        "hermes_image": build_hermes(specs["hermes"]),
    }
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
