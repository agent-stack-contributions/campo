"""Read guest network policy and render the sandbox firewall rules."""

import json
from pathlib import Path
from typing import Any

from control_plane.common.model_routes import HOST as MODEL_HOST
from control_plane.routing import config as routing_config
from control_plane.sandbox import models, network_zones, packages, team, testenv_network
from control_plane.sandbox.release import PACKAGE_DIR
from control_plane.sandbox.services import CHAT

# Setup is for installation; split opens public egress only on the research bridge.
SETUP = "setup"
OFFLINE = "offline"
INTERNET = "internet"
SPLIT = "split"
RESEARCH_BRIDGE = "campo-research"
POLICY_FILES = {
    SETUP: "isolation.nft",
    OFFLINE: "offline.nft",
    INTERNET: "internet.nft",
    SPLIT: "split.nft",
}
INTERNET_MARKER = "internet-access"
OFFLINE_MARKER = "offline"
SPLIT_MARKER = "split-network"


def network_policy(private: Path) -> str:
    """The saved guest firewall policy. Split takes priority over legacy markers.

    The offline marker is one-way, so an older Campo release that doesn't know the
    opt-in marker still closes the guest. The opt-in marker is the positive record.
    """
    if (private / SPLIT_MARKER).exists():
        return SPLIT
    if (private / INTERNET_MARKER).exists():
        return INTERNET
    if (private / OFFLINE_MARKER).exists():
        return OFFLINE
    return SETUP


def save_network_access(request: dict[str, Any]) -> bool:
    """Record the opt-in before the firewall is written, so the policy reads it back.

    Turning the setting off also records the offline marker, so the guest fails closed.
    An absent setting on a guest that never opted in changes nothing.
    """
    from control_plane.sandbox import install, zone_placement

    if "network_zones" in request:
        zone_placement.save_policy(install.PRIVATE / "team", request)
    split = install.PRIVATE / SPLIT_MARKER
    if network_zones.parse(request):
        (install.PRIVATE / OFFLINE_MARKER).touch(mode=0o600)
        split.touch(mode=0o600)
        (install.PRIVATE / INTERNET_MARKER).unlink(missing_ok=True)
        return True
    if split.exists():
        # Clear the marker only after the replacement firewall has been written.
        return True
    marker = install.PRIVATE / INTERNET_MARKER
    if request.get("internet_access"):
        if marker.exists():
            return False
        marker.touch(mode=0o600)
        return True
    if not marker.exists():
        return False
    marker.unlink(missing_ok=True)
    (install.PRIVATE / OFFLINE_MARKER).touch(mode=0o600)
    return True


def package_safety_age(private: Path) -> int | None:
    """The release-delay default for clients that reach a registry directly.

    With no shared repository a client still gets the delay, so a package published in
    the last few days is not installed straight away.
    """
    if (private / INTERNET_MARKER).exists() and not packages.saved(private):
        return packages.DEFAULT_SAFETY_AGE_DAYS
    return None


# Every post-setup policy (OFFLINE, INTERNET, and SPLIT) blocks public outbound
# traffic from the guest OS itself (`chain output`); INTERNET and SPLIT only open
# container bridges. Background APT units therefore cannot reach Ubuntu mirrors,
# and leaving them enabled lets apt-daily-upgrade hang on retries and causes
# unattended-upgrades.service to block systemctl poweroff for up to 30 minutes
# (TimeoutStopSec=1800) during snapshot shutdown.
OFFLINE_APT_DISABLE_UNITS = (
    "apt-daily.timer",
    "apt-daily-upgrade.timer",
    "unattended-upgrades.service",
)
OFFLINE_APT_STOP_UNITS = (
    *OFFLINE_APT_DISABLE_UNITS,
    "apt-daily.service",
    "apt-daily-upgrade.service",
)
OFFLINE_APT_UNITS = OFFLINE_APT_STOP_UNITS


def disable_offline_apt_timers() -> None:
    """Disable and stop guest APT units under post-setup firewall policies."""
    from control_plane.sandbox import install

    listed = install.run(
        "sudo",
        "systemctl",
        "list-unit-files",
        "--no-legend",
        "--no-pager",
        *OFFLINE_APT_STOP_UNITS,
        capture=True,
    )
    present_set = {
        parts[0]
        for line in listed.splitlines()
        if (parts := line.split()) and parts[0] in OFFLINE_APT_STOP_UNITS
    }
    to_disable = [u for u in OFFLINE_APT_DISABLE_UNITS if u in present_set]
    to_stop = [u for u in OFFLINE_APT_STOP_UNITS if u in present_set]
    if to_disable:
        install.run("sudo", "systemctl", "disable", *to_disable)
    if to_stop:
        # Use --no-block so applying the firewall neither waits on a stuck HTTP
        # retry nor force-kills dpkg mid-unpack. Trade-off: an already-running
        # apt-daily-upgrade.service stop job could still delay an immediate
        # poweroff until it exits; subsequent boots never start disabled units.
        install.run("sudo", "systemctl", "stop", "--no-block", *to_stop)


def rewrite_firewall(private: Path) -> None:
    """Write the guest firewall, closing the guest unless it opted in.

    A guest still on the setup policy has not been closed by a repository
    import yet, so it fails closed here instead of leaving public egress open
    off the back of the saved setup policy. This mirrors the closure the first
    repository import makes in forge.lock.
    """
    from control_plane.sandbox import install

    policy = network_policy(private)
    install.guarded_network(
        policy=OFFLINE if policy == SETUP else policy, install_tools=False
    )


def guarded_network(
    *,
    policy: str = SETUP,
    install_tools: bool = True,
    test_ports: list[int] | None = None,
) -> None:
    from control_plane.sandbox import install

    if policy not in POLICY_FILES:
        raise RuntimeError("Unknown sandbox network policy.")
    if policy == SETUP and install_tools:
        install.run(
            "sudo", "apt-get", "install", "-y", "--no-install-recommends", "nftables"
        )
    uplinks = {
        row["dev"]
        for family in ("-4", "-6")
        for row in json.loads(
            install.run("ip", family, "-json", "route", "show", "default", capture=True)
        )
    }
    if not uplinks or any(not item.replace("-", "").isalnum() for item in uplinks):
        raise RuntimeError("Could not identify the guest's outbound interfaces.")
    rules = (
        (install.ROOT / PACKAGE_DIR / POLICY_FILES[policy])
        .read_text()
        .replace(
            "table inet campo_sandbox {",
            "table inet campo_sandbox {\n    set uplinks { type ifname; elements = "
            + json.dumps(sorted(uplinks)).replace("[", "{").replace("]", "}")
            + "; }",
        )
    )
    rules = add_service_routes(rules, install.PRIVATE, policy)
    if test_ports is None:
        test_ports = testenv_network.test_routes(install.PRIVATE)
    rules = testenv_network.allow_tests(
        rules, test_ports, team.MODEL_BRIDGE, forward=policy != SPLIT
    )
    # Persist only our table. Do not flush Docker's rules on load.
    rules = "destroy table inet campo_sandbox\n" + rules
    install.run("sudo", "nft", "--check", "-f", "-", data=rules)
    install.run("sudo", "nft", "-f", "-", data=rules)
    install.run("sudo", "tee", "/etc/nftables.conf", data=rules, capture=True)
    install.run("sudo", "systemctl", "enable", "nftables.service")
    if policy == INTERNET:
        (install.PRIVATE / INTERNET_MARKER).touch(mode=0o600)
    elif policy == OFFLINE:
        # Keep the offline marker: an older release reads it and stays closed.
        (install.PRIVATE / OFFLINE_MARKER).touch(mode=0o600)
        (install.PRIVATE / INTERNET_MARKER).unlink(missing_ok=True)
    if policy in (INTERNET, OFFLINE):
        (install.PRIVATE / SPLIT_MARKER).unlink(missing_ok=True)
    ensure_loopback_name(CHAT)
    if policy != SETUP:
        disable_offline_apt_timers()


def local_model_probe_routes(private: Path) -> set[tuple[str, int]]:
    """Return `(host, port)` pairs for keyless local model endpoints probed by delivery.

    The pull-request sync timer (`campo-delivery-reconcile`) runs directly in the
    guest OS namespace and checks `/v1/models` on each keyless local endpoint listed
    in `delivery/routing.json`. Allow only those exact endpoints in `chain output` so
    keyed or paid model gateways and container traffic remain scoped to `chain forward`.
    """
    path = private / "delivery" / routing_config.STAGED
    if not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError, ValueError):
        return set()
    if not isinstance(data, dict) or not data.get("enabled"):
        return set()
    local = data.get("local")
    if not isinstance(local, dict):
        return set()
    routes: set[tuple[str, int]] = set()
    for url in local.values():
        if not isinstance(url, str):
            continue
        _, host, port = models.origin(url)
        routes.add((host, port))
    return routes


def add_service_routes(rules: str, private: Path, policy: str) -> str:
    from control_plane.sandbox import tool_delivery

    package_port = packages.saved(private).get("port")
    output_routes: set[tuple[str, int]] = set()
    if package_port is not None:
        output_routes.add((MODEL_HOST, int(package_port)))
    output_routes |= local_model_probe_routes(private)
    if output_routes:
        output = "hook output priority -5; policy accept;\n"
        if rules.count(output) != 1:
            raise RuntimeError("Could not locate the sandbox output firewall hook.")
        allow_output = "".join(
            f"        oifname @uplinks ip daddr {host} tcp dport {port} return\n"
            for host, port in sorted(output_routes)
        )
        rules = rules.replace(output, output + allow_output)
    routes = model_ports(private, package_port)
    # Hosted project tools are always allowed for private workers (never for
    # the public research bridge under split networking) so private analysis
    # scripts can call explicitly approved tool gateways while general internet
    # stays closed and public researchers remain isolated.
    tool_routes = tool_delivery.addresses(private)
    if policy == SPLIT and package_port is not None:
        routes.add((MODEL_HOST, package_port))
    if routes or tool_routes or policy in (INTERNET, SPLIT):
        return add_model_routes(
            rules,
            routes,
            internet=policy == INTERNET,
            split=policy == SPLIT,
            private_routes=tool_routes,
        )
    return rules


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
    rules: str,
    routes: set[tuple[str, int]],
    *,
    internet: bool = False,
    split: bool = False,
    private_routes: set[tuple[str, int]] | None = None,
) -> str:
    from control_plane.sandbox import install

    marker = "hook forward priority -5; policy accept;\n"
    if rules.count(marker) != 1:
        raise RuntimeError("Could not locate the sandbox forward firewall hook.")
    bridge = f'iifname {{ "{install.MODEL_BRIDGE}", "{team.MODEL_BRIDGE}" }} oifname @uplinks'
    bridges = (
        (bridge, f'iifname "{RESEARCH_BRIDGE}" oifname @uplinks')
        if split
        else (bridge,)
    )
    shared = routes if split else routes | (private_routes or set())
    allow = "".join(
        f"        {ingress} ip daddr {host} tcp dport {port} return\n"
        for ingress in bridges
        for host, port in sorted(shared)
    )
    if split and private_routes:
        # Private-only routes (approved hosted project tool gateways) stay
        # reachable from private worker bridges without opening them to
        # RESEARCH_BRIDGE. Retest tests/test_split_hosted_tools.py before
        # changing bridge scoping.
        private_only = private_routes - routes
        allow += "".join(
            f"        {bridge} ip daddr {host} tcp dport {port} return\n"
            for host, port in sorted(private_only)
        )
    if split:
        # The split template handles research DNS/public egress and rejects the rest.
        return rules.replace(marker, marker + allow)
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
    from control_plane.sandbox import install

    if host not in Path("/etc/hosts").read_text().split():
        install.run(
            "sudo", "tee", "-a", "/etc/hosts", data=f"127.0.0.1 {host}\n", capture=True
        )


def configure_packages(request: dict[str, Any]) -> bool:
    from control_plane.sandbox import install, zone_placement

    access_changed = install.save_network_access(request)
    configured = request.get("packages") or packages.saved(install.PRIVATE)
    changed = packages.configure(install.PRIVATE, request.get("packages"))
    # Reconcile a previously interrupted apply, a changed file or a changed setting.
    if (install.PRIVATE / SPLIT_MARKER).exists() and "network_zones" not in request:
        policy = INTERNET if request.get("internet_access") else OFFLINE
        install.guarded_network(policy=policy, install_tools=False)
    elif configured or changed or access_changed:
        install.rewrite_firewall(install.PRIVATE)
    safety_age = install.package_safety_age(install.PRIVATE)
    for filename, services in (
        ("hermes.compose.json", [install.PROFILE]),
        ("paperclip.compose.json", team.workers(install.PRIVATE)),
    ):
        path = install.PRIVATE / filename
        if path.exists():
            changed = (
                packages.update_overlay(
                    path, services, install.PRIVATE, safety_age=safety_age
                )
                or changed
            )
    zone_placement.reconcile(install.ROOT, install.PRIVATE, install.STATE)
    return changed
