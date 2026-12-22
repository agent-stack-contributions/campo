"""Add host-owned test VM SSH routes to the existing sandbox firewall."""

import json
import os
import sys
from pathlib import Path

from control_plane.common.model_routes import HOST as MODEL_HOST

ROUTES = "test-ports.json"


def test_ports(value: object) -> list[int]:
    if not isinstance(value, list) or any(
        type(port) is not int or not 1024 <= port <= 65535 for port in value
    ):
        raise ValueError("Invalid test VM SSH ports.")
    if len(value) != len(set(value)):
        raise ValueError("Test VMs must use distinct SSH ports.")
    return sorted(value)


def test_routes(private: Path) -> list[int]:
    source = private / ROUTES
    return (
        test_ports(json.loads(source.read_text())["ports"]) if source.is_file() else []
    )


def allow_tests(
    rules: str, ports: list[int], bridge: str, *, forward: bool = True
) -> str:
    if not ports:
        return rules
    allowed = "{ " + ", ".join(map(str, ports)) + " }"
    hooks = [("output", "")]
    if forward:
        hooks.append(("forward", f'iifname "{bridge}" '))
    for hook, ingress in hooks:
        marker = f"hook {hook} priority -5; policy accept;\n"
        if rules.count(marker) != 1:
            raise RuntimeError(f"Missing sandbox firewall {hook} hook.")
        rules = rules.replace(
            marker,
            marker + f"        {ingress}oifname @uplinks ip daddr "
            f"{MODEL_HOST} tcp dport {allowed} return\n",
        )
    return rules


def main() -> None:
    from control_plane.sandbox import install, settings, team

    os.umask(0o077)
    install.require_guest()
    ports = test_ports(json.load(sys.stdin))
    with team.deployment_lock(install.PRIVATE):
        install.guarded_network(
            policy=install.network_policy(install.PRIVATE),
            install_tools=False,
            test_ports=ports,
        )
        settings.atomic_json(install.PRIVATE / ROUTES, {"ports": ports})


if __name__ == "__main__":
    main()
