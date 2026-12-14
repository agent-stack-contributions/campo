"""Prove concurrent native hires use different recipe-owned profile stores."""

import argparse
import json
import secrets
import tempfile
from pathlib import Path

from .check import PYTHON, RECIPE, Fixture, auth, eventually
from .transport import Http, docker

READ = """
import json, sys
from pathlib import Path

prefix = Path('/opt/data/profiles')
own, peer = [prefix / name / '.env' for name in sys.argv[1:]]
assert own.is_file() and own.stat().st_mode & 0o777 == 0o600
with own.open('rb') as credential:
    assert credential.read(1)
try:
    with peer.open('rb') as credential:
        credential.read(1)
except FileNotFoundError:
    print(json.dumps({'own_credential_read': True, 'peer_credential_read': False,
                      'reason': 'peer store not mounted'}))
else:
    raise AssertionError('A managed profile opened its peer credential file')
"""


class TwoSlots(Fixture):
    """Use the same isolated Compose project recipe for both worker stores."""

    def __init__(self, root, args):
        super().__init__(root, args)
        token = root / "second-admin-token"
        token.write_text(secrets.token_hex(32))
        token.chmod(0o444)
        override = root / "second.yml"
        override.write_text(
            f"""
services:
  server:
    volumes:
      - {json.dumps(str(token) + ":/run/secrets/second-hermes-admin:ro")}
  second-store:
    extends:
      file: {json.dumps(str(RECIPE / "profile.compose.yml"))}
      service: store
    entrypoint: [install, -d, -m, "0700", -o, "11002", -g, "11002", /var/lib/hermes-slot/active, /var/lib/hermes-slot/retired]
    volumes:
      - second-hermes:/var/lib/hermes-slot
  second-worker:
    extends:
      file: {json.dumps(str(RECIPE / "profile.compose.yml"))}
      service: hermes
    network_mode: service:server
    environment:
      HERMES_UID: "11002"
      HERMES_GID: "11002"
    depends_on: !override
      second-store:
        condition: service_completed_successfully
    volumes:
      - &second-active
        type: volume
        source: second-hermes
        target: /opt/data
        volume:
          subpath: active
      - second-supervisor:/run/hermes-service
  second-dashboard:
    extends:
      file: {json.dumps(str(RECIPE / "profile.compose.yml"))}
      service: dashboard
    command: [dashboard, --host, 127.0.0.1, --port, "9120", --no-open]
    network_mode: service:second-worker
    user: "11002:11002"
    environment:
      GATEWAY_HEALTH_URL: http://127.0.0.1:18643/health
    volumes:
      - *second-active
      - second-hermes:/var/lib/hermes-slot
      - second-supervisor:/run/hermes-service
      - {json.dumps(str(token) + ":/run/secrets/hermes-admin:ro")}
volumes:
  second-hermes:
  second-supervisor:
"""
        )
        self.compose += ("-f", str(override))
        self.second_token = token
        self.recursive = args.recursive

    def run(self):
        self.start()
        project = self.enroll()
        if self.recursive:
            company = self.board.expect(
                f"/api/companies/{self.company}",
                {"reportingLineHiringPolicy": {"enabled": True}},
                "PATCH",
            )
            assert company["reportingLineHiringPolicy"] == {
                "enabled": True,
                "maxDepth": 10,
                "maxDirectReports": 30,
            }
        caller = self.manager()
        second_admin = Http(
            self.board.container,
            9120,
            {"X-Hermes-Session-Token": self.second_token.read_text()},
        )
        eventually(
            "second Dashboard",
            lambda: second_admin.call("/api/profiles"),
            lambda result: result[0] == 200,
        )
        policy = json.loads(self.policy.read_text())
        policy["slots"].append(
            {
                "port": 18643,
                "adminUrl": "http://127.0.0.1:9120",
                "adminTokenFile": "/run/secrets/second-hermes-admin",
            }
        )
        self.policy.write_text(json.dumps(policy))
        first, first_profile = self.hire(caller, "agents")
        worker_hirer = caller
        if self.recursive:
            lead_key = self.board.expect(
                f"/api/agents/{first}/keys", {"name": "Disposable lead"}, status=201
            )["token"]
            worker_hirer = Http(self.board.container, 3100, auth(lead_key))
        second, second_profile = self.hire(worker_hirer, "agent-hires")
        if self.recursive:
            other = self.board.expect(
                f"/api/companies/{self.company}/agents",
                {"name": "Unrelated root", "adapterType": "process"},
                status=201,
            )["id"]
            code, refusal = worker_hirer.call(
                f"/api/agents/{second}", {"reportsTo": other}, "PATCH"
            )
            assert code == 403
            assert refusal["error"] == "Choose a manager within your reporting line"
            print(
                json.dumps(
                    {"lead": first, "worker": second, "cross_line": refusal["error"]}
                ),
                flush=True,
            )

        for client, profile, other in (
            (self.admin, first_profile, second_profile),
            (second_admin, second_profile, first_profile),
        ):
            names = {row["name"] for row in client.expect("/api/profiles")["profiles"]}
            assert profile in names
            assert other not in names
        second_worker = docker(*self.compose, "ps", "-q", "second-worker")
        for worker, uid, own, peer in (
            (self.worker, 11001, first_profile, second_profile),
            (second_worker, 11002, second_profile, first_profile),
        ):
            result = docker(
                "exec", "--user", str(uid), worker, PYTHON, "-c", READ, own, peer
            )
            print(
                json.dumps({"profile": own, "peer": peer, **json.loads(result)}),
                flush=True,
            )

        self.report(first, project)
        first_slot = self.worker, self.admin, self.gateway
        self.worker, self.admin = second_worker, second_admin
        self.gateway = Http(self.board.container, 18643)
        self.report(second, project)
        self.retire(second, second_profile)
        self.worker, self.admin, self.gateway = first_slot
        self.retire(first, first_profile)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paperclip-image", required=True)
    parser.add_argument("--hermes-image", required=True)
    parser.add_argument("--task-bridge", required=True, type=Path)
    parser.add_argument("--recursive", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="managed-isolation-") as directory:
        fixture = TwoSlots(Path(directory), args)
        try:
            fixture.run()
        finally:
            docker(*fixture.compose, "down", "-v")


if __name__ == "__main__":
    main()
