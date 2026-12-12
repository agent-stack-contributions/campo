"""Prepare the sandbox's inventory and run the existing Campo playbooks in its VM."""

import json
import os
import secrets
import shutil
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from control_plane.sandbox import (
    approvals,
    board_chat,
    capacity,
    models,
    organization,
    packages,
    paperclip_cli,
    staffing,
    team,
    testenv_network,
    vault,
)
from control_plane.sandbox.health import (
    MODEL_HOST,
    check_hermes_model,
    check_hermes_route,
)
from control_plane.sandbox.release import PACKAGE_DIR
from control_plane.sandbox.release import ROOT as ROOT
from control_plane.sandbox.services import (
    CHAT,
    FORGEJO_HEALTH_PATH,
    STACK,
    Agent,
    activate_agent,
    owner_setup,
    stage_zulip_trust,
    wait,
)
from control_plane.sandbox.settings import atomic_json

HOME = Path(os.environ.get("CAMPO_GUEST_HOME", str(ROOT.parent)))
PRIVATE = HOME / "private"
# The host streams recipe output to the terminal without keeping it. A failed
# update's diagnostics read the failing task from this copy of the last run.
RECIPE_LOG = HOME / "logs" / "recipe.log"
STATE = HOME / "stack"
NETWORK = STACK
PROFILE = "campo-agent"
EMAIL = "owner@example.test"
MODEL_BRIDGE = "campo-model"
MODEL_KEY_ENV = models.KEY_ENV
ZULIP_SECRETS = (
    "postgres_password",
    "memcached_password",
    "rabbitmq_password",
    "redis_password",
    "secret_key",
    "email_password",
)


def run(*argv: str, capture: bool = False, data: str | None = None) -> str:
    return (
        subprocess.run(  # noqa: S603 -- fixed tool arguments in the Lima guest
            argv,
            cwd=ROOT,
            input=data,
            text=True,
            capture_output=capture,
            check=True,
            timeout=1800,
        ).stdout
        or ""
    )


# The three guest firewall policies. `setup` keeps the install-time rule set,
# `offline` closes the guest, and `internet` opens public addresses to the agent
# containers only.
SETUP = "setup"
OFFLINE = "offline"
INTERNET = "internet"
POLICY_FILES = {
    SETUP: "isolation.nft",
    OFFLINE: "offline.nft",
    INTERNET: "internet.nft",
}
INTERNET_MARKER = "internet-access"
OFFLINE_MARKER = "offline"


def closed_guest() -> bool:
    """True when a guest was closed before the markers existed.

    An older Campo release recorded the policy only in the rules file it left behind.
    """
    path = Path("/etc/nftables.conf")
    return path.is_file() and any(
        line.strip() == "oifname @uplinks counter reject"
        for line in path.read_text().splitlines()
    )


def network_policy(private: Path) -> str:
    """The saved guest firewall policy. A recorded opt-in outranks the offline marker.

    The offline marker is one-way, so an older Campo release that doesn't know the
    opt-in marker still closes the guest. The opt-in marker is the positive record.
    """
    if (private / INTERNET_MARKER).exists():
        return INTERNET
    if (private / OFFLINE_MARKER).exists() or closed_guest():
        return OFFLINE
    return SETUP


def save_network_access(request: dict[str, Any]) -> bool:
    """Record the opt-in before the firewall is written, so the policy reads it back.

    Turning the setting off also records the offline marker, so the guest fails closed.
    An absent setting on a guest that never opted in changes nothing.
    """
    marker = PRIVATE / INTERNET_MARKER
    if request.get("internet_access"):
        if marker.exists():
            return False
        marker.touch(mode=0o600)
        return True
    if not marker.exists():
        return False
    marker.unlink(missing_ok=True)
    (PRIVATE / OFFLINE_MARKER).touch(mode=0o600)
    return True


def package_safety_age(private: Path) -> int | None:
    """The release-delay default for clients that reach a registry directly.

    With no shared repository a client still gets the delay, so a package published in
    the last few days is not installed straight away.
    """
    if (private / INTERNET_MARKER).exists() and not packages.saved(private):
        return packages.DEFAULT_SAFETY_AGE_DAYS
    return None


def rewrite_firewall(private: Path) -> None:
    """Write the guest firewall, closing the guest unless it opted in.

    A guest still on the setup policy has not been closed by a repository
    import yet, so it fails closed here instead of leaving public egress open
    off the back of the saved setup policy. This mirrors the closure the first
    repository import makes in forge.lock.
    """
    policy = network_policy(private)
    guarded_network(policy=OFFLINE if policy == SETUP else policy, install_tools=False)


def guarded_network(
    *,
    policy: str = SETUP,
    install_tools: bool = True,
    test_ports: list[int] | None = None,
) -> None:
    if policy not in POLICY_FILES:
        raise RuntimeError("Unknown sandbox network policy.")
    if policy == SETUP and install_tools:
        run("sudo", "apt-get", "install", "-y", "--no-install-recommends", "nftables")
    uplinks = {
        row["dev"]
        for family in ("-4", "-6")
        for row in json.loads(
            run("ip", family, "-json", "route", "show", "default", capture=True)
        )
    }
    if not uplinks or any(not item.replace("-", "").isalnum() for item in uplinks):
        raise RuntimeError("Could not identify the guest's outbound interfaces.")
    rules = (
        (ROOT / PACKAGE_DIR / POLICY_FILES[policy])
        .read_text()
        .replace(
            "table inet campo_sandbox {",
            "table inet campo_sandbox {\n    set uplinks { type ifname; elements = "
            + json.dumps(sorted(uplinks)).replace("[", "{").replace("]", "}")
            + "; }",
        )
    )
    package_port = packages.saved(PRIVATE).get("port")
    if package_port is not None:
        output = "hook output priority -5; policy accept;\n"
        if rules.count(output) != 1:
            raise RuntimeError("Could not locate the sandbox output firewall hook.")
        rules = rules.replace(
            output,
            output
            + f"        oifname @uplinks ip daddr {MODEL_HOST} tcp dport {int(package_port)} return\n",
        )
    routes = model_ports(PRIVATE, package_port)
    if routes or policy == INTERNET:
        rules = add_model_routes(rules, routes, internet=policy == INTERNET)
    if test_ports is None:
        test_ports = testenv_network.test_routes(PRIVATE)
    rules = testenv_network.allow_tests(rules, test_ports, team.MODEL_BRIDGE)
    # Persist only our table. Do not flush Docker's rules on load.
    rules = "destroy table inet campo_sandbox\n" + rules
    run("sudo", "nft", "--check", "-f", "-", data=rules)
    run("sudo", "nft", "-f", "-", data=rules)
    run("sudo", "tee", "/etc/nftables.conf", data=rules, capture=True)
    run("sudo", "systemctl", "enable", "nftables.service")
    if policy == INTERNET:
        (PRIVATE / INTERNET_MARKER).touch(mode=0o600)
    elif policy == OFFLINE:
        # Keep the offline marker: an older release reads it and stays closed.
        (PRIVATE / OFFLINE_MARKER).touch(mode=0o600)
        (PRIVATE / INTERNET_MARKER).unlink(missing_ok=True)
    ensure_loopback_name(CHAT)


def model_ports(private: Path, package_port: int | None) -> set[tuple[str, int]]:
    file = private / "model-routes.json"
    if file.is_file():
        routes = json.loads(file.read_text())
    elif (private / "model.json").is_file():
        routes = {"default": json.loads((private / "model.json").read_text())}
    else:
        return set()
    allowed = {models.address(model, guest=True)[1:] for model in routes.values()}
    if package_port is not None:
        allowed.add((MODEL_HOST, package_port))
    return allowed


def add_model_routes(
    rules: str, routes: set[tuple[str, int]], *, internet: bool = False
) -> str:
    marker = "hook forward priority -5; policy accept;\n"
    if rules.count(marker) != 1:
        raise RuntimeError("Could not locate the sandbox forward firewall hook.")
    bridge = f'iifname {{ "{MODEL_BRIDGE}", "{team.MODEL_BRIDGE}" }} oifname @uplinks'
    allow = "".join(
        f"        {bridge} ip daddr {host} tcp dport {port} return\n"
        for host, port in sorted(routes)
    )
    # With internet access on, the agent bridges may reach public addresses. Private,
    # LAN and metadata addresses still hit the private_destinations reject, and every
    # other bridge still stops at the offline reject below.
    tail = (
        f"        {bridge} jump private_destinations\n        {bridge} counter accept\n"
        if internet
        else f"        {bridge} counter reject\n"
    )
    return rules.replace(marker, marker + allow + tail)


def ensure_loopback_name(host: str) -> None:
    if host not in Path("/etc/hosts").read_text().split():
        run("sudo", "tee", "-a", "/etc/hosts", data=f"127.0.0.1 {host}\n", capture=True)


def read_model_key() -> str | None:
    path = PRIVATE / "model-key"
    if not path.is_file():
        return None
    return path.read_text().strip() or None


def resume_model_key(api_key: str | None) -> str | None:
    model_key = read_model_key()
    saved_key = model_key
    env = PRIVATE / "hermes.env"
    prefixes = (f"{MODEL_KEY_ENV}=", f"{models.OAUTH_TOKEN_ENV}=")
    if saved_key is None and env.is_file():
        saved_key = (
            next(
                (
                    line.partition("=")[2]
                    for line in env.read_text().splitlines()
                    if line.startswith(prefixes)
                ),
                None,
            )
            or None
        )
    if api_key is not None and api_key != saved_key:
        raise RuntimeError("Use a new sandbox name to change the model endpoint key.")
    if saved_key and model_key is None:
        path = PRIVATE / "model-key"
        path.write_text(saved_key + "\n")
        path.chmod(0o600)
    return saved_key


def token(name: str) -> str:
    path = PRIVATE / name
    if not path.exists():
        path.write_text(secrets.token_hex(24) + "\n")
    return path.read_text().strip()


def config(
    ports: dict[str, int],
    browser_urls: dict[str, str] | None = None,
    *,
    external_vault: bool = False,
    files: Iterable[str] = (),
) -> dict[str, Any]:
    browser_urls = browser_urls or {}
    origin = f"http://127.0.0.1:{ports['paperclip']}"
    chat_authority = (
        urlsplit(browser_urls["zulip"]).netloc
        if browser_urls
        else f"{CHAT}:{ports['zulip']}"
    )
    chat_host = chat_authority.partition(":")[0]
    chat = f"https://{chat_host}:{ports['zulip']}"
    git = f"http://127.0.0.1:{ports['forgejo']}"
    components = {
        "paperclip": {
            "endpoint": origin,
            "health_url": origin + "/api/health",
            "port": ports["paperclip"],
            "gateway_network": NETWORK,
            "start_timeout": 900,
            "ca_bundle_file": str(PRIVATE / "hermes.crt"),
        },
        "zulip": {
            "endpoint": chat,
            "hostname": chat_authority,
            "administrator": EMAIL,
            "port": ports["zulip"],
            "email_host": "disabled.invalid",
            "gateway_network": NETWORK,
            "start_timeout": 900,
        },
        "forgejo": {
            "endpoint": git,
            "port": ports["forgejo"],
            "health_url": git + FORGEJO_HEALTH_PATH,
        },
    }
    for name in ("paperclip", "forgejo"):
        if name in browser_urls:
            components[name]["browser_endpoint"] = browser_urls[name]
    for component in components.values():
        component.update(mode="managed", installation="new")
    inventory: dict[str, Any] = {
        "ansible_connection": "local",
        "ansible_python_interpreter": sys.executable,
        "stack_id": STACK,
        "stack_root": str(STATE),
        "stack_components": components,
        "stack_sensitive": {
            "paperclip": {
                "env_file": str(PRIVATE / "paperclip.env"),
                "compose_overlay": str(PRIVATE / "paperclip.compose.json"),
            },
            "zulip": {"secret_directory": str(PRIVATE / "zulip")},
            "forgejo": {"env_file": str(PRIVATE / "forgejo.env")},
        },
    }
    vault.set_inventory(inventory, external_vault, files)
    return inventory


def prepare_dispatch(*, with_agent: bool = True, proxy: str | None = None) -> None:
    pem = PRIVATE / "hermes.pem"
    cert = PRIVATE / "hermes.crt"
    if with_agent and not pem.is_file():
        key = PRIVATE / "hermes.key"
        run(
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-noenc",
            "-days",
            "365",
            "-subj",
            "/CN=campo-hermes",
            "-addext",
            "subjectAltName=DNS:campo-hermes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            capture=True,
        )
        pem.write_bytes(cert.read_bytes() + key.read_bytes())
        key.unlink()
    services: dict[str, Any] = {
        "db": {"restart": "unless-stopped"},
        "server": {
            "restart": "unless-stopped",
            "environment": {
                "PAPERCLIP_TELEMETRY_DISABLED": "1",
                "PAPERCLIP_DB_MIGRATE": "1",
            },
        },
    }
    if with_agent:
        python = HOME / "venv/bin/python"
        image = (
            proxy
            or run(
                str(python),
                "-c",
                "import yaml; print(yaml.safe_load(open('components/orchestration/paperclip/reporting/compose.yml'))"
                "['services']['reporting']['image'])",
                capture=True,
            ).strip()
        )
        services["hermes-dispatch"] = {
            "image": image,
            "read_only": True,
            "user": "1000:1000",
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "networks": {"gateways": {"aliases": ["campo-hermes"]}},
            "volumes": [
                f"{ROOT}/{PACKAGE_DIR}/dispatch.cfg:/usr/local/etc/haproxy/haproxy.cfg:ro",
                f"{pem}:/run/hermes.pem:ro",
            ],
            "restart": "unless-stopped",
        }
    (PRIVATE / "paperclip.compose.json").write_text(json.dumps({"services": services}))


def prepare_files() -> None:
    password = token("database-password")
    (PRIVATE / "paperclip.env").write_text(
        f"BETTER_AUTH_SECRET={token('paperclip-auth')}\nPAPERCLIP_DB_PASSWORD={password}\n"
        f"PAPERCLIP_DATABASE_URL=postgresql://paperclip:{password}@db:5432/paperclip\n"
    )
    (PRIVATE / "forgejo.env").write_text(
        "FORGEJO__database__DB_TYPE=sqlite3\nFORGEJO__security__INSTALL_LOCK=true\n"
    )
    (PRIVATE / "zulip").mkdir(exist_ok=True)
    for name in ZULIP_SECRETS:
        token("zulip/" + name)


def save_inventory(variables: dict[str, Any], path: Path) -> None:
    atomic_json(
        path,
        {"all": {"children": {"agent_stack": {"hosts": {"localhost": variables}}}}},
    )


def read_inventory(path: Path) -> dict[str, Any]:
    saved = json.loads(path.read_text())
    return dict(saved["all"]["children"]["agent_stack"]["hosts"]["localhost"])


def play(
    variables: dict[str, Any],
    recipe: str = "deploy",
    *,
    root: Path = ROOT,
    tools: Path | None = None,
    inventory: Path | None = None,
) -> None:
    inventory = inventory or PRIVATE / "inventory.json"
    tools = tools or HOME
    for name in ("paperclip", "zulip", "hermes"):
        if (
            name in variables["stack_components"]
            and (STATE / name / "release.json").is_file()
        ):
            # The shared recipe validates the exact previously fetched commit.
            variables["stack_components"][name]["offline"] = True
    save_inventory(variables, inventory)
    venv = tools / "venv/bin"
    # Execute the target's recipes and ansible.cfg, including when restoring an older release.
    RECIPE_LOG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    RECIPE_LOG.unlink(missing_ok=True)
    environment = os.environ | {
        "ANSIBLE_COLLECTIONS_PATH": str(tools / "collections"),
        "ANSIBLE_LOG_PATH": str(RECIPE_LOG),
    }
    # Shared orchestration playbooks pass a bare name (resolved under deploy/playbooks/);
    # component-owned playbooks pass a repo-relative path containing '/' (e.g.
    # components/governance/board/deploy/board-governance.yml). `recipe` must remain a
    # trusted code literal (never operator- or PR-influenced input); audit all
    # `install.play()` callers before changing the '/' discriminator.
    playbook = recipe if "/" in recipe else f"deploy/playbooks/{recipe}.yml"
    subprocess.run(  # noqa: S603 -- fixed executable and reviewed local inventory
        [
            str(venv / "ansible-playbook"),
            "-i",
            str(inventory),
            playbook,
        ],
        cwd=root,
        env=environment,
        check=True,
        timeout=1800,
    )


def prepare_guest(*, cached: bool = False) -> None:
    guarded_network()
    if not run(
        "docker",
        "network",
        "ls",
        "--filter",
        f"name=^{NETWORK}$",
        "--quiet",
        capture=True,
    ).strip():
        run("docker", "network", "create", "--internal", NETWORK)
    venv = HOME / "venv"
    os.environ["ANSIBLE_COLLECTIONS_PATH"] = str(HOME / "collections")
    if cached:
        return
    run("python3", "-m", "venv", str(venv))
    run(str(venv / "bin/pip"), "install", "--require-hashes", "-r", "requirements.lock")
    run(
        str(venv / "bin/ansible-galaxy"),
        "collection",
        "install",
        "-r",
        "requirements.yml",
    )


def hermes_config(
    inventory: dict[str, Any],
    paperclip_port: int,
    configured: Agent,
    model: dict[str, Any],
    api_key: str | None = None,
) -> None:
    files = PRIVATE / "hermes.compose.json"
    files.write_text(
        json.dumps(
            {
                "services": {
                    PROFILE: {
                        "networks": {"model": {"gw_priority": 1}},
                        "volumes": [
                            f"{ROOT}/components/agent-runtime/hermes/hire/report.py:/opt/native-hire/report.py:ro",
                            f"{STATE}/paperclip/task-helper:/opt/native-hire/task-helper:ro",
                            *paperclip_cli.mounts(PRIVATE),
                        ],
                    }
                },
                "networks": {
                    "model": {
                        "driver": "bridge",
                        "driver_opts": {"com.docker.network.bridge.name": MODEL_BRIDGE},
                    }
                },
            }
        )
    )
    packages.update_overlay(files, [PROFILE], PRIVATE)
    bot = configured.bot
    chat_host = inventory["stack_components"]["zulip"]["hostname"].partition(":")[0]
    env = PRIVATE / "hermes.env"
    env.write_text(
        f"API_SERVER_HOST=0.0.0.0\nAPI_SERVER_PORT=8642\nAPI_SERVER_KEY={token('gateway-key')}\n"
        f"PAPERCLIP_API_URL=http://paperclip:{paperclip_port}\nPAPERCLIP_BRIDGE_API_KEY={configured.bridge_key}\n"
        f"ZULIP_EMAIL={bot['email']}\nZULIP_API_KEY={bot['api_key']}\nZULIP_SITE=https://{chat_host}\n"
        f"ZULIP_ALLOWED_USERS={bot['owner_email']}\nZULIP_OWNER_EMAIL={bot['owner_email']}\n"
        "ZULIP_CHATMODE=onmessage\nZULIP_DM_POLICY=allowlist\n"
        "ZULIP_REQUIRE_MENTION=true"
        + (f"\nPAPERCLIP_API_KEY={configured.lead_key}" if configured.lead_key else "")
        + (f"\n{models.key_env(model, MODEL_KEY_ENV)}=" + api_key if api_key else "")
        + "\n"
    )
    settings = managed_profile_config(model, api_key)
    paperclip_cli.register_skill(settings)
    if configured.lead_key:
        settings["platform_toolsets"]["api_server"].append("terminal")
    # Keep plugin settings that the model route rendered, such as the Claude egress proxy.
    board_chat.apply_zulip_config(settings)
    inventory["stack_components"]["hermes"] = {
        "mode": "managed",
        "installation": "new",
        "endpoint": "http://127.0.0.1:8642",
        "approvals": approvals.mode(PRIVATE),
        "gateway_network": NETWORK,
        "ca_bundle_file": str(PRIVATE / "zulip.crt"),
        "roles": [
            {
                "profile": PROFILE,
                "env_file": str(env),
                "configuration": settings,
                "instructions": (
                    organization.coordinator_instructions(
                        PRIVATE / "team",
                        (ROOT / PACKAGE_DIR / "team-lead.md").read_text()
                        + "\n"
                        + staffing.WRITING_BRIEF,
                    )
                    if configured.lead_key
                    else "Work on assigned tasks and record the result in Paperclip."
                ),
            }
        ],
    }
    inventory["stack_sensitive"]["hermes"] = {"compose_overlay": str(files)}


def managed_profile_config(model: dict[str, Any], key: str | None) -> dict[str, Any]:
    policy = json.loads(
        (ROOT / "components/agent-runtime/hermes/hire/policy.example.json").read_text()
    )
    return model_configuration(policy["profileConfig"], model, key)


def team_profile_config(model: dict[str, Any], key: str | None) -> dict[str, Any]:
    profile = managed_profile_config(model, key)
    paperclip_cli.register_skill(profile)
    profile["platform_toolsets"]["api_server"].append("terminal")
    return approvals.profile_config(profile, approvals.mode(PRIVATE))


def model_configuration(
    settings: dict[str, Any], model: dict[str, Any], api_key: str | None
) -> dict[str, Any]:
    return models.render(
        settings,
        model,
        models.key_env(model, MODEL_KEY_ENV) if api_key else None,
        guest=True,
    )


def require_guest() -> None:
    if Path("/etc/campo-sandbox").read_text().strip() != "lima":
        raise RuntimeError("Run the sandbox installer inside its Campo Lima VM.")


def prepared_image(*, required: bool) -> str | None:
    from control_plane.sandbox.cache import PREPARED, input_digest

    marker = PREPARED / "manifest.json"
    if not marker.is_file():
        if required:
            raise RuntimeError(
                "The selected disk is missing the prepared Campo inputs."
            )
        return None
    metadata = json.loads(marker.read_text())
    if metadata["inputs"] != input_digest(ROOT):
        raise RuntimeError(
            "The prepared guest does not match this checkout's pinned inputs."
        )
    return str(metadata["hermes_image"])


def require_empty_disk(*, prepared: bool) -> None:
    if PRIVATE.exists() or STATE.exists():
        raise RuntimeError("The selected disk already contains a Campo sandbox.")
    if prepared and (
        run("docker", "ps", "-aq", capture=True).strip()
        or run("docker", "volume", "ls", "-q", capture=True).strip()
    ):
        raise RuntimeError(
            "A prepared disk must have no containers or service volumes."
        )


def admit_instance(instance_id: str, *, prepared: bool) -> None:
    # Launch records from before instance IDs can still resume their existing data.
    if not instance_id:
        return
    marker = HOME / "instance-id"
    refusal = "The selected disk already contains a Campo sandbox."
    if marker.is_file():
        if marker.read_text().strip() != instance_id:
            raise RuntimeError(refusal)
        return
    require_empty_disk(prepared=prepared)
    pending = marker.with_suffix(".tmp")
    pending.write_text(instance_id + "\n")
    pending.replace(marker)


def stage_prepared_sources(inventory: dict[str, Any]) -> None:
    from control_plane.sandbox.cache import PREPARED

    for name in ("paperclip", "zulip"):
        root = STATE / name
        root.mkdir(parents=True, exist_ok=True)
        (root / ".stack-owner").write_text(inventory["stack_id"] + "\n")
        if not (root / "upstream").exists():
            shutil.copytree(PREPARED / name, root / "upstream", symlinks=True)
        inventory["stack_components"][name]["offline"] = True


def verify_installed_model(model: dict[str, Any] | None, key: str | None) -> None:
    if model is not None:
        routes, keys = saved_model_routes()
        selected = routes.get("lead", model)
        selected_key = keys["lead"] if "lead" in keys else resume_model_key(key)
        if "endpoint" in selected or selected.get("transport") == models.CLAUDE:
            check_hermes_route(PROFILE, selected, selected_key)
        else:
            check_hermes_model(
                PROFILE, selected["name"], selected["port"], selected_key
            )


def main(
    ports: dict[str, int],
    model: dict[str, Any] | None = None,
    api_key: str | None = None,
    package_config: dict[str, Any] | None = None,
    deployment: dict[str, Any] | None = None,
) -> None:
    os.umask(0o077)
    require_guest()
    image = prepared_image(required=os.environ.get("CAMPO_REQUIRE_PREPARED") == "1")
    admit_instance(os.environ.get("CAMPO_INSTANCE_ID", ""), prepared=image is not None)
    if (PRIVATE / "installed").is_file():
        verify_installed_model(model, api_key)
        return
    PRIVATE.mkdir(mode=0o700, exist_ok=True)
    if model is not None:
        if api_key is not None:
            (PRIVATE / "model-key").write_text(api_key + "\n")
        (PRIVATE / "model.json").write_text(json.dumps(model) + "\n")
    deployment = deployment or {}
    if model is not None and "agent_models" in deployment:
        save_model_routes(model, deployment)
    prepare_files()
    packages.configure(PRIVATE, package_config)
    inventory = config(
        ports,
        deployment.get("browser_urls"),
        external_vault=deployment.get("external_vault", False),
        files=vault.file_kinds(deployment),
    )
    native = {
        name: values["endpoint"]
        for name, values in inventory["stack_components"].items()
    }
    ensure_loopback_name(
        inventory["stack_components"]["zulip"]["hostname"].partition(":")[0]
    )
    if image is not None:
        stage_prepared_sources(inventory)
    prepare_guest(cached=image is not None)
    from control_plane.sandbox import cache

    specs, _ = cache.manifests()
    inventory["stack_components"]["paperclip"]["runtime_image"] = (
        cache.paperclip_runtime(specs["paperclip"], cached=image is not None)
    )
    inventory["stack_components"]["paperclip"]["stage_task_helper"] = model is not None
    prepare_dispatch(with_agent=model is not None)
    if model is not None:
        inventory["stack_components"]["forgejo"]["gateway_network"] = NETWORK
        managed = cache.managed_hermes(cached=image is not None)
        stage_paperclip_cli(
            inventory["stack_components"]["paperclip"]["runtime_image"],
            cached=image is not None,
        )
        prepare_team(
            managed,
            model,
            api_key,
            deployment.get("organization"),
            mounts=vault.worker_paths(STATE, inventory),
        )
    if model is None:
        inventory["stack_components"]["paperclip"].pop("ca_bundle_file")
    play(inventory)
    configured = owner_setup(
        native, PRIVATE, EMAIL, token, with_agent=model is not None
    )
    if model is not None and configured is not None:
        # Owner setup exports the sandbox's Zulip certificate.
        packages.configure(PRIVATE, package_config)
        start_hermes(inventory, ports["paperclip"], configured, model, image)
    if packages.saved(PRIVATE) or (PRIVATE / INTERNET_MARKER).exists():
        rewrite_firewall(PRIVATE)
    (PRIVATE / "installed").touch()


def stage_paperclip_cli(image: str, *, cached: bool) -> None:
    from control_plane.sandbox.cache import PREPARED

    cli = PREPARED / paperclip_cli.NAME
    if not cached:
        paperclip_cli.build(image, cli)
    paperclip_cli.stage(cli, PRIVATE)


def prepare_team(
    image: str,
    model: dict[str, Any],
    key: str | None,
    seed: dict[str, Any] | None = None,
    *,
    mounts: object = None,
) -> None:
    file = PRIVATE / "paperclip.compose.json"
    overlay = json.loads(file.read_text())
    stage_zulip_trust(PRIVATE)
    addition = team.compose(
        ROOT,
        PRIVATE,
        image,
        STATE / "paperclip/task-helper",
        mounts=mounts,
    )
    server = overlay["services"]["server"]
    server["environment"].update(addition["services"]["server"].pop("environment"))
    server.update(addition["services"].pop("server"))
    dispatch = overlay["services"]["hermes-dispatch"]
    dispatch.pop("networks")
    dispatch["network_mode"] = "service:server"
    overlay["services"].update(addition.pop("services"))
    overlay.update(addition)
    file.write_text(json.dumps(overlay))
    packages.update_overlay(file, team.workers(PRIVATE), PRIVATE)
    capacity.enable(ROOT, PRIVATE, STATE)
    save_team_model_key(key, model)
    if seed is not None:
        organization.save(PRIVATE / "team", seed)


def save_model_routes(model: dict[str, Any], request: dict[str, Any]) -> None:
    assigned = {"default": model, **request.get("agent_models", {})}
    catalog = request.get("catalog", {})
    catalog_keys = {
        alias: models.catalog_route_key(alias, assigned) for alias in catalog
    }
    atomic_json(
        PRIVATE / "model-routes.json",
        assigned | {key: catalog[alias] for alias, key in catalog_keys.items()},
    )
    atomic_json(
        PRIVATE / "model-route-names.json",
        {"catalog": catalog_keys, "assignments": list(assigned)},
    )
    atomic_json(PRIVATE / "model-keys.json", request.get("model_keys", {}))


def saved_model_routes() -> tuple[dict[str, Any], dict[str, Any]]:
    routes, keys = PRIVATE / "model-routes.json", PRIVATE / "model-keys.json"
    return (
        json.loads(routes.read_text()) if routes.is_file() else {},
        json.loads(keys.read_text()) if keys.is_file() else {},
    )


def save_team_model_key(key: str | None, model: dict[str, Any]) -> None:
    environment = PRIVATE / "team/model.env"
    name = models.key_env(model, MODEL_KEY_ENV)
    environment.write_text(f"{name}={key}\n" if key else "")
    environment.chmod(0o600)


def start_hermes(
    inventory: dict[str, Any],
    paperclip_port: int,
    configured: Agent,
    model: dict[str, Any],
    image: str | None,
) -> None:
    api_key = read_model_key()
    policy = team_profile_config(model, api_key)
    projects = configured.paperclip.call(
        f"/api/companies/{configured.company}/projects"
    )
    project = next(item["id"] for item in projects if item["name"] == "Sandbox")
    team.configure(
        PRIVATE / "team", configured.company, project, paperclip_port, policy
    )
    hermes_config(inventory, paperclip_port, configured, model, api_key)
    if image is not None:
        inventory["stack_components"]["hermes"]["runtime_image"] = image
    play(inventory)
    if "endpoint" in model or model.get("transport") == models.CLAUDE:
        check_hermes_route(PROFILE, model, api_key)
    else:
        check_hermes_model(PROFILE, model["name"], model["port"], api_key)
    gateway_state = (
        STATE / f"hermes/roles/{PROFILE}/profiles/{PROFILE}/gateway_state.json"
    )
    wait(
        "Hermes Zulip attachment",
        lambda: (
            json.loads(gateway_state.read_text()) if gateway_state.is_file() else {}
        ),
        lambda state: (
            state.get("platforms", {}).get("zulip", {}).get("state") == "connected"
        ),
    )
    activate_agent(configured)


if __name__ == "__main__":
    if sys.argv[1] == "--status":
        if not (PRIVATE / "installed").exists():
            print("Setup is incomplete. Retry sandbox apply to finish.")
        print(
            run(
                "docker", "ps", "--format", "{{.Names}}: {{.Status}}", capture=True
            ).strip()
        )
    else:
        # The endpoint credential travels over stdin only, never guest argv.
        model_credentials = json.loads(sys.stdin.read() or "{}")
        main(
            json.loads(sys.argv[1]),
            json.loads(sys.argv[2]),
            model_credentials.get("api_key"),
        )
