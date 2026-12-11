"""Execute Ansible against a synthetic API contract; not a native Paperclip qualification."""

import json
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


class ContractServer(ThreadingHTTPServer):
    agents: dict[str, dict[str, Any]]


class Contract(BaseHTTPRequestHandler):
    @property
    def agents(self) -> dict[str, dict[str, Any]]:
        return cast(ContractServer, self.server).agents

    def log_message(self, *_):
        pass

    def reply(self, status, data):
        raw = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer synthetic-operator-token":
            return self.reply(403, {"error": "denied"})
        if "/companies/" in self.path:
            return self.reply(200, list(self.agents.values()))
        return self.reply(200, self.agents[self.path.rsplit("/", 1)[-1]])

    def do_POST(self):
        if self.headers.get("Authorization") != "Bearer synthetic-operator-token":
            return self.reply(403, {"error": "denied"})
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        body.update(id=str(uuid4()), status="paused")
        self.agents[body["id"]] = body
        self.reply(201, body)

    def do_PATCH(self):
        if self.headers.get("Authorization") != "Bearer synthetic-operator-token":
            return self.reply(403, {"error": "denied"})
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        role = self.agents[self.path.rsplit("/", 1)[-1]]
        assert role["status"] == "paused"
        role.update(body)
        self.reply(200, role)


def usable_loopback() -> bool:
    """True when this host can listen on 127.0.0.1 at all.

    The offline check container runs the suite with `--network=none`, where the
    loopback interface is unreachable (`docker run --network none` leaves `lo`
    down). That is a host prerequisite, not a defect in the organization
    playbook, so the test skips with a reason instead of failing red there.
    """
    try:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
    except OSError:
        return False
    return True


def test_two_organizations_are_configuration_only_and_paused_by_default(
    tmp_path, hermetic
):
    if not usable_loopback():
        pytest.skip("needs a loopback listener; the offline check image has no network")
    agents: dict[str, dict[str, Any]] = {}

    server = ContractServer(("127.0.0.1", 0), Contract)
    server.agents = agents
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    token = tmp_path / "operator.token"
    token.write_text("synthetic-operator-token")
    token.chmod(0o600)
    try:
        for deployment, parent, child in [
            ("example-studio", "design-lead", "design-reviewer"),
            ("example-cooperative", "operations-lead", "assurance-lead"),
        ]:
            roles = [
                {
                    "profile": parent,
                    "title": parent.replace("-", " ").title(),
                    "gateway_url": "https://agents.example.org/p/" + parent,
                    "gateway_secret_id": str(uuid4()),
                },
                {
                    "profile": child,
                    "title": child.replace("-", " ").title(),
                    "manager_profile": parent,
                    "task_timeout_seconds": 5400,
                    "gateway_url": "https://agents.example.org/p/" + child,
                    "gateway_secret_id": str(uuid4()),
                },
            ]
            config = {
                "ansible_connection": "local",
                "stack_id": deployment,
                "stack_paperclip_origin": f"http://127.0.0.1:{server.server_port}",
                "stack_paperclip_company": str(uuid4()),
                "stack_paperclip_operator_token_file": str(token),
                "stack_roles": roles,
            }
            inventory = tmp_path / (deployment + ".yml")
            inventory.write_text(
                yaml.safe_dump(
                    {
                        "all": {
                            "children": {
                                "agent_stack": {"hosts": {"localhost": config}}
                            }
                        }
                    }
                )
            )
            for _ in range(2):
                completed = subprocess.run(  # noqa: S603 -- fixed native fixture commands and argument vectors; no candidate command input
                    [
                        str(Path(sys.executable).with_name("ansible-playbook")),
                        "-i",
                        str(inventory),
                        str(ROOT / "deploy/playbooks/organization.yml"),
                    ],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    timeout=120,
                    env=hermetic.env(),
                )
                assert completed.returncode == 0, completed.stdout + completed.stderr
            owned = [
                a
                for a in agents.values()
                if a["metadata"]["stackDeployment"] == deployment
            ]
            assert len(owned) == 2
            manager = next(a for a in owned if a["metadata"]["profile"] == parent)
            report = next(a for a in owned if a["metadata"]["profile"] == child)
            assert report["reportsTo"] == manager["id"]
            assert manager["adapterConfig"]["timeoutSec"] == 14400
            assert report["adapterConfig"]["timeoutSec"] == 5400
            assert all(
                a["status"] == "paused" and a["permissions"]["canCreateAgents"] is False
                for a in owned
            )
        assert len(agents) == 4
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
