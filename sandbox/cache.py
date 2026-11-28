"""Preload a disposable guest before it has any service data or credentials."""

import hashlib
import json
from pathlib import Path
from typing import Any

from sandbox.install import PRIVATE, ROOT, STATE, prepare_guest, require_guest, run

PREPARED = ROOT.parent / "prepared"
INPUTS = (
    "catalog/components.yml",
    "qualification/ci/ubuntu-24.04.yaml",
    "requirements.lock",
    "requirements.yml",
    "ansible/roles/component/templates/hermes.Dockerfile.j2",
    "recipes/paperclip-reporting/compose.yml",
)


def input_digest(source: Path) -> str:
    digest = hashlib.sha256()
    for path in INPUTS:
        digest.update(hashlib.sha256((source / path).read_bytes()).digest())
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


def manifests() -> tuple[dict[str, Any], str]:
    python = ROOT.parent / "venv/bin/python"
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
    python = ROOT.parent / "venv/bin/python"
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
    if PRIVATE.exists() or STATE.exists():
        raise RuntimeError(
            "Prepare the base in a guest that has never hosted a Campo stack."
        )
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


if __name__ == "__main__":
    main()
