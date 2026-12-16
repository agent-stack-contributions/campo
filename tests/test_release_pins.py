"""Keep independently consumed native configuration aligned with frozen inputs."""

import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
PINS = json.loads((ROOT / "qualification/ci/artifacts.json").read_text())


@pytest.mark.parametrize("system", ["debian-12", "ubuntu-24.04"])
def test_native_guest_uses_the_frozen_artifact_manifest(system):
    config = yaml.safe_load((ROOT / f"qualification/ci/{system}.yaml").read_text())
    assert config["minimumLimaVersion"] == PINS["lima_version"]
    assert len(config["images"]) == 1
    image = config["images"][0]
    assert image["location"] == PINS["guest_images"][system]["url"]
    assert image["digest"] == PINS["guest_images"][system]["digest"]
    script = "\n".join(task["script"] for task in config["provision"])
    assert f"docker-install/{PINS['docker_install_revision']}/install.sh" in script
    assert f"{PINS['docker_install_sha256']}  /tmp/docker-install.sh" in script
    if system == "ubuntu-24.04":
        assert f"docker_version={PINS['docker_engine_version']}\n" in script
        assert f"compose_version={PINS['compose_version']}\n" in script
        assert 'VERSION="$docker_version" sh /tmp/docker-install.sh' in script
        assert "/compose/releases/download/v${compose_version}/" in script
    else:
        assert (
            f"VERSION={PINS['docker_engine_version']} sh /tmp/docker-install.sh"
            in script
        )
        assert f"/compose/releases/download/v{PINS['compose_version']}/" in script
    assert (
        f"{PINS['compose_sha256']}  /usr/local/lib/docker/cli-plugins/docker-compose"
        in script
    )
    assert "sha256sum --check" in script


def test_published_zulip_wheel_matches_the_frozen_manifest():
    recipe = (
        ROOT / "components/agent-runtime/hermes/deploy/templates/hermes.Dockerfile.j2"
    ).read_text()
    match = re.search(r"zulip==([\d.]+) --hash=sha256:([a-f0-9]{64})", recipe)
    assert match is not None
    version, digest = match.groups()
    assert version == PINS["zulip_client_wheel"]["version"]
    assert digest == PINS["zulip_client_wheel"]["sha256"]
    assert "--require-hashes" in recipe
    assert "--only-binary=:all:" in recipe
