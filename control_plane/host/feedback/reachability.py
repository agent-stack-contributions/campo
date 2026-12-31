"""Check that a Hermes container can reach the feedback bridge on the host.

A firewall that drops incoming traffic by default (UFW, nftables) also drops requests
from Docker's own networks to the host, so the bridge can look healthy from the host
while every agent container times out. Only a request sent from inside a container
shows that, so this check runs `curl` there. It never changes firewall rules: that
needs root and is the operator's decision.
"""

from __future__ import annotations

import ipaddress
import json
import re
import shutil
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from control_plane.common.constants import CheckResult
from control_plane.host.feedback.bridge import feedback_service_name
from control_plane.host.feedback.config import feedback_allowed

if TYPE_CHECKING:
    from control_plane.host.config import HostConfig

# Short loopback probe timeout keeps `campo host doctor` responsive when a
# service is down or not started yet.
_PROBE_TIMEOUT_SECONDS = 3.0


def tcp_open(host: str, port: int, timeout: float = _PROBE_TIMEOUT_SECONDS) -> bool:
    """Return True when a TCP connection to host:port succeeds before timeout."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


CHECK_NAME = "bridge reachable from Hermes container"
CONTAINER_HOST = "host.docker.internal"
# A dropped packet gives no answer, so this is how long doctor waits on a blocked
# host. The bridge answers /health locally without any outside call.
CURL_TIMEOUT_SECONDS = 5
# Bounds a hung Docker daemon. Must stay above CURL_TIMEOUT_SECONDS plus the time
# `docker compose exec` needs to start, or a blocked port reads as "could not check".
DOCKER_TIMEOUT_SECONDS = 20
CURL_COULD_NOT_RESOLVE = 6
HTTP_OK = 200
# Docker names a network's Linux interface `br-` plus the first 12 characters of the
# network ID, unless the network sets this option.
BRIDGE_NAME_OPTION = "com.docker.network.bridge.name"
NETWORK_ID_PREFIX = 12
# UFW and iptables read a trailing `+` as "any interface starting with this".
ANY_DOCKER_NETWORK = "br-+"


@dataclass(frozen=True)
class _Network:
    """What Docker reports about the network the Hermes containers share."""

    interface: str = ""
    subnets: tuple[str, ...] = ()
    fixed_name: bool = False


class _CouldNotCheckError(Exception):
    """The request was never sent, so nothing is known about reachability."""

    def __init__(self, reason: str, fix: str) -> None:
        super().__init__(reason)
        self.fix = fix


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603 -- fixed docker commands, no shell
            args,
            capture_output=True,
            text=True,
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=DOCKER_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise _CouldNotCheckError(
            f"docker did not answer within {DOCKER_TIMEOUT_SECONDS}s",
            "Check that the Docker daemon is healthy, then run doctor again.",
        ) from error
    except OSError as error:
        raise _CouldNotCheckError(
            f"docker could not be started ({error})",
            "Check the Docker installation, then run doctor again.",
        ) from error


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:200] if lines else "no error message"


def _running_service(config: HostConfig, compose: list[str]) -> str:
    """Return a running Hermes service whose profile may use feedback."""
    services = [
        f"hermes-{profile.id}"
        for profile in config.hermes.profiles
        if feedback_allowed(config.feedback, profile)
    ]
    listed = _run([*compose, "ps", "--status", "running", "--services"])
    if listed.returncode != 0:
        raise _CouldNotCheckError(
            f"docker compose failed: {_last_line(listed.stderr)}",
            "Check that the Docker daemon is running, that this user may use it and "
            "that the Compose plugin is installed.",
        )
    running = set(listed.stdout.split())
    for service in services:
        if service in running:
            return service
    raise _CouldNotCheckError(
        f"no Hermes container that may use feedback is running ({', '.join(services)})",
        "Run `campo host apply` or check the container logs, then run doctor again.",
    )


def _probe(compose: list[str], service: str, port: int) -> tuple[bool, str, int]:
    """Request /health inside the container; return pass, detail and curl's exit code."""
    result = _run(
        [
            *compose,
            "exec",
            "-T",
            service,
            "curl",
            "-sS",
            # Test the direct network path even if the profile sets a proxy.
            "--noproxy",
            "*",
            "--max-time",
            str(CURL_TIMEOUT_SECONDS),
            "-w",
            "\n%{http_code}",
            f"http://{CONTAINER_HOST}:{port}/health",
        ]
    )
    body, _, code = result.stdout.rpartition("\n")
    # curl prints the status line even when it cannot connect (as 000). Without it,
    # curl never ran: `docker compose exec` reuses the same exit codes for its own
    # errors, so the exit code alone cannot tell the two apart.
    if not re.fullmatch(r"\d{3}", code):
        raise _CouldNotCheckError(
            f"curl did not run in {service}: {_last_line(result.stderr)}",
            f"Check that {service} is healthy and its image contains curl.",
        )
    if result.returncode != 0:
        return False, _last_line(result.stderr), result.returncode
    try:
        healthy = json.loads(body) == {"status": "ok"}
    except ValueError:
        healthy = False
    if int(code) == HTTP_OK and healthy:
        return True, f"HTTP 200 from {service}", 0
    return False, f"HTTP {code}, not the bridge's health answer", 0


def _container_addresses(compose: list[str], service: str) -> tuple[str, ...]:
    """Return host.docker.internal's addresses in the container, IPv4 first."""
    try:
        result = _run(
            [*compose, "exec", "-T", service, "getent", "ahosts", CONTAINER_HOST]
        )
    except _CouldNotCheckError:
        return ()
    found: list[str] = []
    for line in result.stdout.splitlines():
        try:
            address = str(ipaddress.ip_address(line.split()[0]))
        except (IndexError, ValueError):
            continue
        if address not in found:
            found.append(address)
    # Newer Docker versions can add an IPv6 entry; Campo's examples use IPv4.
    return tuple(sorted(found, key=lambda address: ":" in address))


def _inspect_network(docker: str, name: str) -> _Network:
    """Read the network's Linux interface and subnets; empty when unavailable."""
    try:
        result = _run([docker, "network", "inspect", name])
        data = json.loads(result.stdout)[0]
        fixed = (data.get("Options") or {}).get(BRIDGE_NAME_OPTION, "")
        pools = (data.get("IPAM") or {}).get("Config") or []
        return _Network(
            interface=fixed or f"br-{data['Id'][:NETWORK_ID_PREFIX]}",
            subnets=tuple(pool["Subnet"] for pool in pools if pool.get("Subnet")),
            fixed_name=bool(fixed),
        )
    except (_CouldNotCheckError, ValueError, LookupError, TypeError, AttributeError):
        return _Network()


def _allow_rule(network: _Network, address: str, port: int) -> str:
    """Explain one UFW rule that keeps working when Docker recreates the network."""
    interface = network.interface if network.fixed_name else ANY_DOCKER_NETWORK
    rule = f"`sudo ufw allow in on {interface} to {address} port {port} proto tcp`"
    if network.fixed_name:
        return (
            f"{rule}. It survives recreating the network while the network keeps "
            "its fixed interface name."
        )
    narrow = (
        f" A rule for {network.interface} or its subnet alone is narrower, but can stop "
        "matching when the network is recreated."
        if network.interface
        else ""
    )
    return (
        f"{rule}. It survives recreating the network because it matches every "
        f"interface starting with br-, so other Docker networks can connect too.{narrow}"
    )


def _unreachable(
    config: HostConfig, docker: str, compose: list[str], service: str, error: str
) -> CheckResult:
    """Describe a bridge that listens on the host but not for the container."""
    from control_plane.host.render import host_network_name

    listen, port = config.feedback.listen_host, config.feedback.port
    name = host_network_name(config.name)
    network = _inspect_network(docker, name)
    addresses = _container_addresses(compose, service)
    interface = network.interface or "unknown (docker network inspect failed)"
    detail = (
        f"{service} cannot reach {CONTAINER_HOST}:{port} ({error}); the bridge "
        f"listens on {listen}:{port}; network {name}: interface {interface}, "
        f"subnet {', '.join(network.subnets) or 'unknown'}"
    )
    docs = "See docs/host-deployment.md, Optional platform feedback bridge."
    if addresses and listen not in addresses:
        target = addresses[0]
        return _failed(
            f"{detail}; {CONTAINER_HOST} is {', '.join(addresses)} in the container, "
            "not the listen address",
            f"Set hermes.listen_host to {target}, set feedback.listen_host to the "
            "same address or remove it, and run `campo host apply`. If it still "
            "fails, allow the traffic in the host firewall, for example: "
            f"{_allow_rule(network, target, port)} {docs}",
        )
    return _failed(
        detail,
        "The host firewall probably blocks the container. For UFW, for example: "
        f"{_allow_rule(network, listen, port)} If {listen} is not the default Docker "
        f"gateway that {CONTAINER_HOST} points to, correct hermes.listen_host "
        f"instead. {docs}",
    )


def _failed(detail: str, fix: str) -> CheckResult:
    return CheckResult("feedback", CHECK_NAME, False, detail, fix)


def doctor_feedback_reachability(config: HostConfig) -> list[CheckResult]:
    """Request the bridge's /health from a running Hermes container.

    Returns nothing unless feedback is enabled and Hermes runs in containers. A check
    that could not run is reported as failed, never as a pass.
    """
    if not config.feedback.enabled or config.hermes.runtime != "container":
        return []
    listen, port = config.feedback.listen_host, config.feedback.port
    try:
        docker = shutil.which("docker")
        if docker is None:
            raise _CouldNotCheckError(
                "docker not found on PATH",
                "Install Docker Engine with the Compose plugin.",
            )
        compose_file: Path = config.state_dir / "hermes" / "compose.yaml"
        compose = [docker, "compose", "-f", str(compose_file)]
        if not compose_file.is_file():
            raise _CouldNotCheckError(
                f"missing {compose_file}", "Run `campo host apply` first."
            )
        service = _running_service(config, compose)
        ok, answer, curl_exit = _probe(compose, service, port)
    except _CouldNotCheckError as error:
        return [_failed(f"could not check: {error}", error.fix)]
    if ok:
        return [CheckResult("feedback", CHECK_NAME, True, answer)]
    if not tcp_open(listen, port):
        unit = feedback_service_name(config.name)
        return [
            _failed(
                f"bridge service is not listening on the host at {listen}:{port} "
                f"(from {service}: {answer})",
                f"Check `systemctl --user status {unit}` and "
                f"`journalctl --user -u {unit}`, then re-run `campo host apply`.",
            )
        ]
    if curl_exit == 0:
        return [
            _failed(
                f"{service} got an unexpected answer from {CONTAINER_HOST}:{port} "
                f"({answer})",
                f"Check which host service uses port {port}, and that "
                f"hermes.listen_host is the address of {CONTAINER_HOST}.",
            )
        ]
    if curl_exit == CURL_COULD_NOT_RESOLVE:
        return [
            _failed(
                f"{service} cannot resolve {CONTAINER_HOST} ({answer})",
                "Run `campo host apply` to recreate the container with its "
                f"{CONTAINER_HOST} entry.",
            )
        ]
    return [_unreachable(config, docker, compose, service, answer)]
