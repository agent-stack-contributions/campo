"""Exercise the guest provisioning guard with and without the pinned runtime."""

import pytest
from ruamel.yaml import YAML

from control_plane.sandbox import cli


@pytest.mark.parametrize(("compose_version", "expected"), [("5.8.0", 0), ("", 42)])
def test_lima_bootstrap_skips_downloads_with_pinned_runtime(
    compose_version, expected, hermetic
):
    template = cli.REPO / "qualification/ci/ubuntu-24.04.yaml"
    script = YAML(typ="safe").load(template)["provision"][0]["script"]
    # The guest's runtime guard: only these stubs may answer the script.
    hermetic.tool(
        "docker",
        'if [ "$1" = --version ]; then echo "Docker version 29.10.0, build fixture"; '
        'else echo "$FIXTURE_COMPOSE_VERSION"; fi',
    )
    hermetic.tool("id", "echo 'campo docker'")
    hermetic.tool("systemctl", "exit 0")
    hermetic.tool("apt-get", "exit 42")
    result = hermetic.run(
        ["/bin/bash", "-c", script.replace("{{.User}}", "campo")],
        env={"FIXTURE_COMPOSE_VERSION": compose_version},
        timeout=60,
    )
    assert result.returncode == expected, result.stderr
    if expected == 0:
        # The pinned runtime satisfied the guard: the script provisions nothing.
        assert hermetic.invoked("apt-get") == []
        assert hermetic.invoked("systemctl") == ["is-enabled --quiet docker"]
    else:
        assert hermetic.invoked("apt-get") == ["update -qq"]
