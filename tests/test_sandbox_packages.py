"""Check package settings and their native client configuration."""

import json
from pathlib import Path
from typing import Any

import pytest
from jinja2 import Environment, StrictUndefined

from control_plane.sandbox import guest, install, lifecycle, packages, settings, team


def configured(path: Path) -> dict[str, Any]:
    result = settings.package_settings({"port": 18443, "ca_file": "root-ca.pem"}, path)
    assert result is not None
    return result


def test_native_clients_use_fixed_tls_and_three_day_delay(tmp_path):
    result = configured(tmp_path)
    assert result["ca_file"] == str(tmp_path / "root-ca.pem")
    env = packages.client_environment(result)
    assert (
        env["UV_DEFAULT_INDEX"]
        == "https://192.168.5.2:18443/repository/campo-pypi/simple/"
    )
    assert env["PIP_INDEX_URL"] == env["UV_DEFAULT_INDEX"]
    assert (
        env["npm_config_registry"] == "https://192.168.5.2:18443/repository/campo-npm/"
    )
    assert env["UV_EXCLUDE_NEWER"] == env["PIP_UPLOADED_PRIOR_TO"] == "P3D"
    assert env["npm_config_min_release_age"] == "3"
    assert env["pnpm_config_minimum_release_age"] == "4320"


@pytest.mark.parametrize(
    "bad_path", ["/", "//example.invalid/", "/../admin/", "/npm/?q=x"]
)
def test_registry_route_stays_under_fixed_host(tmp_path, bad_path):
    with pytest.raises(ValueError, match="npm_path"):
        settings.package_settings(
            {"port": 18443, "ca_file": "root-ca.pem", "npm_path": bad_path}, tmp_path
        )


def test_ca_input_accepts_only_public_certificates(tmp_path):
    config = configured(tmp_path)
    Path(config["ca_file"]).write_text("-----BEGIN PRIVATE KEY-----\nfixture\n")
    with pytest.raises(ValueError, match="PEM certificates only"):
        packages.request(config)


@pytest.mark.parametrize(
    "trust",
    [
        {},
        # A worker reaches the sandbox Zulip through its certificate.
        {
            "SSL_CERT_FILE": "/run/zulip-trust.pem",
            "REQUESTS_CA_BUNDLE": "/run/zulip-trust.pem",
        },
    ],
)
def test_native_overlay_is_idempotent_and_removes_only_package_access(tmp_path, trust):
    overlay = tmp_path / "compose.json"
    environment = {"HOME": "/opt/data"} | trust
    initial = {"services": {"worker": {"environment": environment, "volumes": []}}}
    overlay.write_text(json.dumps(initial))
    state = tmp_path / "packages.json"
    state.write_text("{}")
    assert not packages.update_overlay(overlay, ["worker"], tmp_path)
    assert json.loads(overlay.read_text()) == initial
    state.write_text(json.dumps(configured(tmp_path)))
    assert packages.update_overlay(overlay, ["worker"], tmp_path)
    assert not packages.update_overlay(overlay, ["worker"], tmp_path)
    assert json.loads(overlay.read_text())["services"]["worker"]["volumes"] == [
        f"{tmp_path}/packages:/run/campo-packages:ro"
    ]
    state.write_text("{}")
    assert packages.update_overlay(overlay, ["worker"], tmp_path)
    assert json.loads(overlay.read_text()) == initial


def test_bundle_keeps_zulip_trusted_after_owner_setup(tmp_path, monkeypatch):
    system_bundle = tmp_path / "system.pem"
    system_bundle.write_text("system certificate")
    monkeypatch.setattr(packages, "SYSTEM_CA_BUNDLE", system_bundle)
    config = configured(tmp_path) | {"ca": "package certificate"}
    assert packages.configure(tmp_path, config)
    assert not packages.configure(tmp_path, config)

    (tmp_path / "zulip.crt").write_text("chat certificate")
    assert packages.configure(tmp_path, config)
    bundle = tmp_path / "packages" / "ca.pem"
    assert (
        bundle.read_text()
        == "system certificate\npackage certificate\nchat certificate"
    )
    assert not packages.configure(tmp_path, config)


def test_package_removal_updates_existing_overlays_without_model(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    monkeypatch.setattr(install, "guarded_network", lambda **_: None)
    (tmp_path / "packages.json").write_text(json.dumps(configured(tmp_path)))
    hermes = tmp_path / "hermes.compose.json"
    initial = {"services": {install.PROFILE: {"environment": {"HOME": "/opt/data"}}}}
    hermes.write_text(json.dumps(initial))
    assert packages.update_overlay(hermes, [install.PROFILE], tmp_path)
    paperclip = tmp_path / "paperclip.compose.json"
    paperclip.write_text('{"services":{"server":{"image":"test"}}}')

    assert guest.configure_packages({})
    assert json.loads(hermes.read_text())["services"][install.PROFILE] == {
        "environment": {"HOME": "/opt/data"},
        "volumes": [],
    }
    assert paperclip.read_text() == '{"services":{"server":{"image":"test"}}}'


def test_offline_firewall_admits_packages_before_rejecting_uplink(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    (tmp_path / "packages.json").write_text(json.dumps(configured(tmp_path)))
    (tmp_path / "model.json").write_text('{"port":18765}')
    applied = []

    def capture(*args, capture=False, data=None):
        if args[0] == "ip":
            return '[{"dev":"ens3"}]' if args[1] == "-4" else "[]"
        if args == ("sudo", "nft", "-f", "-"):
            applied.append(data)
        return ""

    monkeypatch.setattr(install, "run", capture)
    install.guarded_network(policy=install.OFFLINE, install_tools=False)

    assert len(applied) == 1
    output, forward = applied[0].split("chain forward", maxsplit=1)
    target = "oifname @uplinks ip daddr 192.168.5.2 tcp dport 18443 return"
    reject = "oifname @uplinks counter reject"
    assert output.index(target) < output.index(reject)
    bridge = f'iifname {{ "{install.MODEL_BRIDGE}", "{team.MODEL_BRIDGE}" }} '
    assert forward.index(bridge + target) < forward.index(bridge + reject)


def test_rendered_listener_routes_reads_only_to_package_repositories():
    template = (
        install.ROOT / "components/packages/repository/packages.conf.j2"
    ).read_text()
    rendered = (
        Environment(undefined=StrictUndefined, autoescape=True)
        .from_string(template)
        .render(package_port=18443)
    )
    for ecosystem in ("npm", "pypi"):
        path = f"/repository/campo-{ecosystem}/"
        assert (
            f"location ^~ {path} {{\n"
            f"        limit_except GET {{ deny all; }}\n"
            f"        proxy_pass http://nexus:8081{path};"
        ) in rendered
    assert rendered.count("proxy_pass ") == 2
    assert "location / { return 404; }" in rendered


def test_package_change_with_workers_uses_the_compose_apply(tmp_path):
    previous = {"revision": "a" * 40, "model": {"name": "fixture"}}
    desired = previous | {"packages": configured(tmp_path)}
    record = {"source": "/fixture/source"}

    assert lifecycle.update_operation(record, previous, desired) == "model"
    assert lifecycle.update_operation(record, desired, previous) == "model"
