"""Synthetic configuration contract; rendered recipes also need native execution."""

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import jinja2
import jsonschema
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_reporting_routes_accept_uuid_and_paperclip_issue_identifier():
    config = (
        ROOT / "components/orchestration/paperclip/reporting/haproxy.cfg"
    ).read_text()
    routes = dict(re.findall(r"(?m)^    acl (status|comments) path_reg (\S+)$", config))
    uuid = "12345678-1234-1234-1234-123456789abc"
    for route, suffix in (("status", ""), ("comments", "/comments")):
        assert re.fullmatch(routes[route], f"/api/issues/{uuid}{suffix}")
        assert re.fullmatch(routes[route], f"/api/issues/ENG-42{suffix}")
        assert not re.fullmatch(
            routes[route], f"/api/issues/ENG-42/attachments{suffix}"
        )
        assert not re.fullmatch(
            routes[route], f"/api/issues/ENG-42%2Fattachments{suffix}"
        )


@pytest.mark.parametrize("live", [False, True])
def test_private_zulip_proxy_limits_hosts_and_authenticates_backend(live):
    root = ROOT / "components/chat/zulip/role/zulip_ingress/templates"
    env = jinja2.Environment(  # noqa: S701 -- renders native nginx configuration
        loader=jinja2.FileSystemLoader(root), undefined=jinja2.StrictUndefined
    )
    env.filters["regex_replace"] = lambda value, pattern, replacement: re.sub(
        pattern, replacement, value
    )
    env.filters["regex_escape"] = re.escape
    output = env.get_template("nginx.conf.j2").render(
        zulip_ingress_live=live,
        zulip_ingress_authorities=["chat.example.org", "private.example.org:8448"],
        zulip_ingress={
            "hostname": "chat.example.org",
            "backend_address": "172.30.20.6",
            "preview_port": 18443,
            "certificate": "/private/site.pem",
            "certificate_key": "/private/site.key",
            "ca_file": "/private/ca.pem",
            "live_http_includes": ["/etc/nginx/zulip-include/trusted-ip"],
        },
    )
    assert ("listen 443 ssl;" in output) == live
    assert ("listen 127.0.0.1:18443 ssl;" in output) == (not live)
    assert ("include /etc/nginx/zulip-include/trusted-ip;" in output) == live
    assert "chat\\.example\\.org|private\\.example\\.org:8448" in output
    assert "proxy_ssl_verify on;" in output
    assert "proxy_ssl_name chat.example.org;" in output
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in output
    assert "proxy_set_header X-Forwarded-Proto https;" in output


@pytest.mark.parametrize("conflict", [False, "false"])
def test_conflicting_gateway_topology_is_denied_before_creating_state(
    tmp_path, conflict
):
    state = tmp_path / "state"
    playbook = tmp_path / "reject-conflict.yml"
    playbook.write_text(
        yaml.safe_dump(
            [
                {
                    "hosts": "localhost",
                    "gather_facts": False,
                    "vars": {
                        "component_root": str(state),
                        "component_hermes_runtime_uid": os.getuid(),
                        "component_hermes_runtime_gid": os.getgid(),
                        "component": {
                            "value": {
                                "roles": [
                                    {
                                        "profile": "synthetic-role",
                                        "port": 18601,
                                        "env_file": "/absent/synthetic.env",
                                        "instructions": "Synthetic fixture",
                                        "configuration": {
                                            "model": {"default": "unused"},
                                            "gateway": {"standalone": conflict},
                                        },
                                    }
                                ]
                            }
                        },
                    },
                    "tasks": [
                        {
                            "ansible.builtin.import_tasks": str(
                                ROOT
                                / "components/agent-runtime/hermes/deploy/tasks/hermes.yml"
                            )
                        }
                    ],
                }
            ]
        )
    )
    result = subprocess.run(  # noqa: S603 -- fixed native fixture commands and argument vectors; no candidate command input
        [
            sys.executable,
            "-m",
            "ansible.cli.playbook",
            "-i",
            "localhost,",
            "-c",
            "local",
            str(playbook),
        ],
        text=True,
        capture_output=True,
        timeout=45,
    )
    assert result.returncode != 0
    assert "Conflicting gateway.standalone setting" in result.stdout
    assert not state.exists()


def rendered_profiles(tmp_path, approvals=None, env=None):
    """Run the shared Hermes profile tasks and return each role's config.yaml.

    `env` lets a caller run Ansible through a closed environment (`hermetic`):
    the render must not depend on the ambient PATH, HOME or rootfs.
    """
    output = tmp_path / "profiles.json"
    value = {
        "roles": [
            {
                "profile": "synthetic-role",
                "configuration": {
                    "model": {"default": "unused"},
                    "approvals": {"mode": "manual", "timeout": 60},
                },
            }
        ]
    }
    if approvals is not None:
        value["approvals"] = approvals
    playbook = tmp_path / "profiles.yml"
    playbook.write_text(
        yaml.safe_dump(
            [
                {
                    "hosts": "localhost",
                    "gather_facts": False,
                    "vars": {"component": {"value": value}},
                    "tasks": [
                        {
                            "ansible.builtin.import_tasks": str(
                                ROOT
                                / "components/agent-runtime/hermes/deploy/tasks/hermes-profiles.yml"
                            )
                        },
                        {
                            "ansible.builtin.copy": {
                                "content": "{{ component_hermes_configurations | to_json }}",
                                "dest": str(output),
                                "mode": "0600",
                            }
                        },
                    ],
                }
            ]
        )
    )
    result = subprocess.run(  # noqa: S603 -- fixed native fixture commands and argument vectors; no candidate command input
        [
            sys.executable,
            "-m",
            "ansible.cli.playbook",
            "-i",
            "localhost,",
            "-c",
            "local",
            str(playbook),
        ],
        text=True,
        capture_output=True,
        timeout=45,
        env=env,
    )
    if result.returncode:
        return result.stdout
    return {
        profile: yaml.safe_load(text)
        for profile, text in json.loads(output.read_text()).items()
    }


@pytest.mark.parametrize(
    ("approvals", "mode"), [(False, "off"), ("off", "off"), ("smart", "smart")]
)
def test_a_component_approval_mode_applies_to_every_role(
    tmp_path, hermetic, approvals, mode
):
    config = rendered_profiles(tmp_path, approvals, hermetic.env())["synthetic-role"]
    # A bare YAML off arrives as false and must reach Hermes as off.
    assert config["approvals"] == {"mode": mode, "timeout": 60}
    assert config["gateway"] == {"standalone": True}


def test_without_a_component_approval_mode_each_role_keeps_its_own(tmp_path, hermetic):
    config = rendered_profiles(tmp_path, env=hermetic.env())["synthetic-role"]
    assert config["approvals"] == {"mode": "manual", "timeout": 60}


def test_an_unknown_approval_mode_is_refused(tmp_path):
    assert "must be off, smart or manual" in rendered_profiles(tmp_path, "auto")


def test_a_profile_configuration_change_recreates_its_role():
    def digests(text):
        services = yaml.safe_load(
            render(
                "hermes",
                configurations={"assurance-lead": text, "operations-lead": "x: 1\n"},
            )
        )["services"]
        return {
            name: s["labels"]["org.campo.config-digest"] for name, s in services.items()
        }

    before, after = (
        digests("approvals: {mode: manual}\n"),
        digests("approvals: {mode: 'off'}\n"),
    )
    assert before["assurance-lead"] != after["assurance-lead"]
    assert before["operations-lead"] == after["operations-lead"]


@pytest.mark.parametrize("example", ["single-host", "distributed", "hindsight"])
def test_inventory_examples_match_the_public_contract(example):
    inventory = yaml.safe_load(
        (ROOT / f"examples/host/inventory/{example}/hosts.yml").read_text()
    )
    group = inventory["all"]["children"]["agent_stack"]
    schema = json.loads((ROOT / "config/schemas/inventory.schema.json").read_text())
    for host in group["hosts"].values():
        merged = {**group.get("vars", {}), **(host or {})}
        jsonschema.validate(merged, schema)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://public.example.org",
        "https://owner:secret@example.org",
        "file:///tmp/secret",
    ],
)
def test_insecure_or_credential_bearing_endpoints_are_rejected(endpoint):
    schema = json.loads((ROOT / "config/schemas/inventory.schema.json").read_text())
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(
            {
                "stack_id": "example",
                "stack_root": "/srv/example",
                "stack_components": {
                    "paperclip": {"mode": "external", "endpoint": endpoint}
                },
            },
            schema,
        )


def render(
    name, uid=1001, gid=1001, *, shared_vault=False, configurations=None, **settings
):
    provider_dirs = yaml.safe_load(
        (ROOT / "deploy/roles/component/defaults/main.yml").read_text()
    )["component_provider_dirs"]
    root = ROOT / provider_dirs[name] / "templates"
    env = jinja2.Environment(  # noqa: S701 -- renders Compose YAML, not HTML; escaping would corrupt native values
        loader=jinja2.FileSystemLoader(root), undefined=jinja2.StrictUndefined
    )
    env.filters["to_json"] = json.dumps

    def hash_filter(text: str, name: str) -> str:
        return hashlib.new(name, text.encode()).hexdigest()

    env.filters["hash"] = hash_filter
    catalog = yaml.safe_load((ROOT / "config/catalog/components.yml").read_text())[
        "stack_catalog"
    ]
    return env.get_template(name + ".compose.yml.j2").render(
        component={
            "key": name,
            "value": {
                "endpoint": "https://service.example.org",
                "hostname": "chat.example.org",
                "administrator": "owner@example.org",
                "email_host": "mail.example.org",
                "config_file": "/private/prometheus.yml",
                "roles": [
                    {"profile": "assurance-lead", "port": 18600},
                    {"profile": "operations-lead", "port": 18601},
                ],
                **settings,
            },
        },
        stack_id="synthetic",
        stack_root="/srv/synthetic",
        stack_shared_vault=shared_vault,
        component_hermes_runtime_uid=uid,
        component_hermes_runtime_gid=gid,
        component_hermes_image="example-stack/hermes-zulip:fixture",
        component_hermes_configurations=configurations
        or {
            "assurance-lead": "model: {}\n",
            "operations-lead": "model: {}\n",
        },
        component_spec=catalog[name],
        component_root="/srv/synthetic/" + name,
    )


def test_hermes_mounts_the_shared_vault_only_when_enabled():
    enabled = yaml.safe_load(render("hermes", shared_vault=True))
    for service in enabled["services"].values():
        assert "/srv/synthetic/knowledge/vault:/opt/knowledge" in service["volumes"]
        assert service["environment"]["CAMPO_VAULT"] == "/opt/knowledge"
    assert "/opt/knowledge" not in render("hermes")


@pytest.mark.parametrize(
    "name", ["hermes", "mlflow", "grafana", "prometheus", "forgejo"]
)
def test_rendered_recipes_expose_only_loopback_ports(name):
    spec = yaml.safe_load(render(name))
    for service in spec["services"].values():
        for port in service.get("ports", []):
            assert port.startswith("127.0.0.1:")
        assert not any("docker.sock" in mount for mount in service.get("volumes", []))


def test_paperclip_proxy_sets_public_auth_url_and_keeps_cli_origin():
    browser = "https://paperclip-work.sandbox.example.com:8443"
    loopback = "http://127.0.0.1:3100"
    # Compose's merge tags do not change the values in this file.
    rendered = yaml.safe_load(
        re.sub(
            r": !(?:reset|override)(?=\s)",
            ":",
            render("paperclip", browser_endpoint=browser, endpoint=loopback),
        )
    )
    server = rendered["services"]["server"]
    assert server["ports"] == ["127.0.0.1:3100:3100"]
    environment = server["environment"]
    assert environment["PAPERCLIP_AUTH_BASE_URL_MODE"] == "explicit"
    for key in (
        "PAPERCLIP_PUBLIC_URL",
        "PAPERCLIP_AUTH_PUBLIC_BASE_URL",
        "PAPERCLIP_MANAGED_RUNTIME_PUBLIC_URL",
    ):
        assert environment[key] == browser
    assert environment["BETTER_AUTH_TRUSTED_ORIGINS"] == loopback


def test_two_roles_do_not_share_profile_stores_or_ports():
    services = yaml.safe_load(render("hermes"))["services"]
    assert len(services) == 2
    assert len({tuple(s["volumes"]) for s in services.values()}) == 2
    assert all(s["read_only"] and s["cap_drop"] == ["ALL"] for s in services.values())
    assert len({s["image"] for s in services.values()}) == 1
    for service in services.values():
        assert "build" not in service
        assert service["pull_policy"] == "never"
        assert "entrypoint" not in service
        assert "init" not in service
        assert service["command"][-2:] == ["gateway", "run"]
        assert "/run:exec,mode=755" in service["tmpfs"]
        assert service["environment"]["ZULIP_TOPIC_SESSIONS"] == "true"
        assert service["environment"]["ZULIP_TOPIC_LOCK_DIR"] == "/run/topic-locks"


def test_private_gateway_network_does_not_publish_role_ports():
    spec = yaml.safe_load(
        render(
            "hermes",
            gateway_network="example-private",
            roles=[{"profile": "operations-lead", "gateway_address": "172.30.7.21"}],
        )
    )
    assert spec["networks"]["gateways"] == {
        "name": "example-private",
        "external": True,
    }
    service = spec["services"]["operations-lead"]
    assert "ports" not in service
    assert service["networks"] == {"gateways": {"ipv4_address": "172.30.7.21"}}
    assert service["security_opt"] == ["no-new-privileges:true"]


def test_shared_paperclip_gateway_network_keeps_the_sign_in_origin():
    config = render(
        "paperclip",
        endpoint="http://127.0.0.1:15310",
        port=15310,
        run_scheduler=False,
        gateway_network="example-private",
    )
    assert '"127.0.0.1:15310:15310"' in config
    assert 'PORT: "15310"' in config
    assert 'PAPERCLIP_AUTH_PUBLIC_BASE_URL: "http://127.0.0.1:15310"' in config
    assert 'HEARTBEAT_SCHEDULER_ENABLED: "false"' in config
    assert "PAPERCLIP_ALLOWED_HOSTNAMES: paperclip" in config
    assert "aliases: [paperclip]" in config


def test_accepted_upstream_lock_is_pinned_without_a_second_fork():
    extensions = yaml.safe_load((ROOT / "config/catalog/extensions.yml").read_text())[
        "extensions"
    ]
    lock = next(x for x in extensions if x["id"] == "zulip-topic-lock")
    assert lock["status"] == "merged"
    assert len(lock["revision"]) == 40
    assert not list(ROOT.glob("**/topic_lock.py"))


def test_publication_policy_defaults_private_and_grants_no_visibility_admin():
    p = yaml.safe_load((ROOT / "config/catalog/publication-policy.yml").read_text())
    assert p["repositories"]["default_visibility"] == "private"
    assert p["repositories"]["worker_visibility_administration"] == "denied"
    assert p["upstream"]["routine_bugfix"]["submission"] == "delegated"
    for workflow in (ROOT / ".github/workflows").glob("*.yml"):
        raw = workflow.read_text()
        if workflow.name == "images.yml":
            # CAM-375 permits package publishing, not repository visibility changes.
            image_workflow = yaml.safe_load(raw)
            assert image_workflow["permissions"] == {}
            assert [
                name
                for name, job in image_workflow["jobs"].items()
                if job.get("permissions", {}).get("packages") == "write"
            ] == ["publish"]
        else:
            assert "packages: write" not in raw
        if workflow.name == "owner-review-handoff.yml":
            schema = ROOT / "qualification/quality/metadata_workflow.schema.json"
            jsonschema.validate(yaml.safe_load(raw), json.loads(schema.read_text()))
        else:
            assert "contents: write" not in raw


def test_upgrade_and_restore_do_not_treat_image_rollback_as_database_restore():
    upgrade = (ROOT / "deploy/playbooks/upgrade.yml").read_text()
    recover = (ROOT / "deploy/playbooks/recover.yml").read_text()
    assert "restore_tested" in upgrade
    assert "native_restore_complete" in recover
    assert "down --volumes" not in recover
