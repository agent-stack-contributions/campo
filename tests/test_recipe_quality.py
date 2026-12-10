"""Run established linters against rendered native recipes, without deploying them."""

import subprocess
from pathlib import Path

import jinja2
import pytest
import yaml

from .test_configuration import render

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "name",
    ["paperclip", "zulip", "hermes", "mlflow", "grafana", "prometheus", "forgejo"],
)
def test_compose_matches_the_pinned_native_schema(tmp_path, name):
    output = tmp_path / "compose.yml"
    rendered = render(name)
    if name in {"paperclip", "zulip"}:
        # These are overlays, not complete upstream deployments. Native Compose
        # resolves its !reset/!override tags; the schema cannot parse those tags.
        result = subprocess.run(
            [  # noqa: S607 -- pinned native Compose CLI
                "docker-compose",
                "-f",
                "-",
                "config",
                "--no-interpolate",
                "--no-consistency",
                "--no-env-resolution",
                "--no-path-resolution",
                "--format",
                "json",
            ],
            input=rendered,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        rendered = result.stdout
    output.write_text(rendered)
    result = subprocess.run(  # noqa: S603 -- pinned schema CLI and synthetic rendered input
        ["check-jsonschema", "--builtin-schema", "vendor.compose-spec", str(output)],  # noqa: S607 -- pinned fixture PATH
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("name", ["hermes", "mlflow", "forgejo-runner"])
def test_authored_dockerfiles_pass_hadolint(tmp_path, name):
    component = ROOT / "ansible/roles/component"
    if name == "hermes":
        catalog = yaml.safe_load((ROOT / "config/catalog/components.yml").read_text())
        source = (component / "templates/hermes.Dockerfile.j2").read_text()
        # This template emits a Dockerfile, not HTML.
        rendered = jinja2.Template(source, undefined=jinja2.StrictUndefined).render(
            component_spec=catalog["stack_catalog"][name],
            component_hermes_runtime_uid=1000,
            component_hermes_runtime_gid=1000,
        )
        assert "groupmod -o -g 1000 hermes" in rendered
        assert "usermod -o -u 1000 -g hermes hermes" in rendered
    elif name == "mlflow":
        rendered = (component / "files/mlflow.Dockerfile").read_text()
    else:
        rendered = (ROOT / "qualification/ci/forgejo-runner.Dockerfile").read_text()
    output = tmp_path / "Dockerfile"
    output.write_text(rendered)
    result = subprocess.run(  # noqa: S603 -- pinned linter and synthetic rendered Dockerfile
        ["hadolint", str(output)],  # noqa: S607 -- pinned fixture PATH
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("guest", ["debian-12", "ubuntu-24.04"])
@pytest.mark.parametrize("group", ["provision", "probes"])
def test_authored_guest_scripts_pass_shellcheck(guest, group):
    config = yaml.safe_load((ROOT / f"qualification/ci/{guest}.yaml").read_text())
    for item in config[group]:
        result = subprocess.run(
            ["shellcheck", "--shell", "bash", "-"],  # noqa: S607 -- pinned native linter on the fixture PATH
            input=item["script"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
