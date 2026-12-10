"""Exercise the guest provisioning guard with and without the pinned runtime."""

import hashlib
import json
import os
import subprocess
from unittest.mock import Mock

import pytest
from ruamel.yaml import YAML

from control_plane.sandbox import cli, upgrade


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


@pytest.mark.parametrize("stock", [True, False])
def test_sandbox_refreshes_only_the_original_bootstrap(tmp_path, monkeypatch, stock):
    old = "echo original\n"
    new = "echo 'new script'\n"
    path = tmp_path / "vm/campo-fixture/lima.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"provision": [{"script": old if stock else "echo custom"}]})
    )
    template = tmp_path / "ubuntu.yml"
    template.write_text(json.dumps({"provision": [{"script": new}]}))
    monkeypatch.setattr(
        upgrade, "PREVIOUS_UBUNTU_BOOTSTRAP", hashlib.sha256(old.encode()).hexdigest()
    )
    lab = cli.Sandbox("limactl", tmp_path, "campo-fixture")
    edit = Mock()
    monkeypatch.setattr(lab, "run", edit)
    upgrade.refresh_bootstrap(lab, template)
    if stock:
        edit.assert_called_once_with(
            "edit",
            "--tty=false",
            "--set",
            f".provision[0].script = {json.dumps(new)}",
            "campo-fixture",
        )
    else:
        edit.assert_not_called()
