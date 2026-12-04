"""Exercise the guest provisioning guard with and without the pinned runtime."""

import os
import subprocess

import pytest
from ruamel.yaml import YAML

from sandbox import cli


@pytest.mark.parametrize(("compose_version", "expected"), [("5.8.0", 0), ("", 42)])
def test_lima_bootstrap_skips_downloads_with_pinned_runtime(
    compose_version, expected, tmp_path
):
    template = cli.REPO / "qualification/ci/ubuntu-24.04.yaml"
    script = YAML(typ="safe").load(template)["provision"][0]["script"]
    commands = {
        "docker": (
            'if [ "$1" = --version ]; then echo "Docker version 29.10.0, build fixture"; '
            'else echo "$FIXTURE_COMPOSE_VERSION"; fi'
        ),
        "id": "echo 'campo docker'",
        "systemctl": "exit 0",
        "apt-get": "exit 42",
    }
    for name, body in commands.items():
        executable = tmp_path / name
        executable.write_text(f"#!/bin/sh\n{body}\n")
        executable.chmod(0o700)
    result = subprocess.run(  # noqa: S603 -- repository provision script with fixture tools
        ["bash", "-c", script.replace("{{.User}}", "campo")],  # noqa: S607
        env=dict(
            os.environ,
            PATH=f"{tmp_path}{os.pathsep}{os.defpath}",
            FIXTURE_COMPOSE_VERSION=compose_version,
        ),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == expected, result.stderr
