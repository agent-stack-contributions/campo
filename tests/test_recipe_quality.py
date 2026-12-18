"""Run established linters against rendered native recipes, without deploying them."""

import json
import subprocess
from pathlib import Path

import jinja2
import pytest
import yaml

from control_plane.sandbox import install, team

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
    if name == "hermes":
        catalog = yaml.safe_load((ROOT / "config/catalog/components.yml").read_text())
        source = (
            ROOT
            / "components/agent-runtime/hermes/deploy/templates/hermes.Dockerfile.j2"
        ).read_text()
        # This template emits a Dockerfile, not HTML.
        rendered = jinja2.Template(source, undefined=jinja2.StrictUndefined).render(
            component_spec=catalog["stack_catalog"][name],
            component_hermes_runtime_uid=1000,
            component_hermes_runtime_gid=1000,
        )
        assert "groupmod -o -g 1000 hermes" in rendered
        assert "usermod -o -u 1000 -g hermes hermes" in rendered
    elif name == "mlflow":
        rendered = (
            ROOT / "components/experiments/mlflow/deploy/files/mlflow.Dockerfile"
        ).read_text()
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


def test_rendered_sandbox_services_have_healthchecks(guest, monkeypatch):
    monkeypatch.setattr(install, "ROOT", ROOT)
    install.PRIVATE.mkdir()
    (install.PRIVATE / "paperclip.env").touch()
    install.prepare_dispatch(proxy="fixture/proxy:local")
    overlay = json.loads((install.PRIVATE / "paperclip.compose.json").read_text())
    team_dir = install.PRIVATE / "team"
    team_dir.mkdir()
    slot = (11001, 18642, 18643)
    (team_dir / team.REGISTRY).write_text(json.dumps([team.slot_entry(slot)]))
    workers = team.compose(ROOT, install.PRIVATE, "fixture/hermes:local", guest)

    paperclip = native_services(render("paperclip"))
    paperclip["hermes-dispatch"] = overlay["services"]["hermes-dispatch"]
    paperclip.update(
        (name, spec) for name, spec in workers["services"].items() if name != "server"
    )
    # The worker inherits its probe from the same recipe used by Compose.
    worker = paperclip["slot-11001"]
    recipe = worker["extends"]
    worker["healthcheck"] = native_services(Path(recipe["file"]).read_text())[
        recipe["service"]
    ]["healthcheck"]
    store = "slot-11001-store"
    assert worker["depends_on"][store]["condition"] == "service_completed_successfully"
    for services in (
        paperclip,
        native_services(render("zulip", gateway_network="gateways")),
        native_services(render("forgejo")),
        native_services(render("forgejo", postgres=True)),
        native_services(
            render("hermes", gateway_network="gateways", ca_bundle_file="/ca")
        ),
    ):
        for name, service in services.items():
            if name == store:  # The volume initializer must exit, not stay healthy.
                continue
            probe = service.get("healthcheck", {})
            assert not probe.get("disable"), name
            assert probe.get("test", [None])[0] in {"CMD", "CMD-SHELL"}, name
            assert int(probe["start_interval"].removesuffix("s")) <= 5, (name, probe)
            assert int(probe["interval"].removesuffix("s")) >= 30, (name, probe)
            probe_cmd = " ".join(probe.get("test", []))
            if name == "rabbitmq":
                assert "rabbitmq-diagnostics" not in probe_cmd, probe
            if name == "server":
                assert "node " not in probe_cmd, probe
            if name.endswith("-dashboard"):
                assert "python" not in probe_cmd, probe
            for dependency, spec in service.get("depends_on", {}).items():
                if dependency != store:
                    assert spec["condition"] == "service_healthy", (name, dependency)


def native_services(rendered):
    class OverlayLoader(yaml.SafeLoader):
        """Read service fields without applying Compose's merge tags."""

    # These tags affect volumes, build and published ports, not readiness fields.
    for tag in ("!override", "!reset"):
        OverlayLoader.add_constructor(tag, lambda _loader, _node: None)
    return yaml.load(rendered, Loader=OverlayLoader)["services"]  # noqa: S506 -- SafeLoader subclass
