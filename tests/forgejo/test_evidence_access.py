"""Opt-in live evidence-access checks against a disposable Forgejo fixture."""

import base64
import json
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

from control_plane.clients.forgejo import ForgejoClient
from control_plane.delivery import evidence
from control_plane.delivery.evidence_forgejo import NO, UNKNOWN, YES, ForgejoAccess


def _paperclip_server(reviewer_id: str, company_id: str) -> tuple[HTTPServer, str]:
    agent = {
        "id": reviewer_id,
        "companyId": company_id,
        "access": {"membership": {"status": "active"}},
        "permissions": {"trustPreset": "standard"},
        "adapterType": "hermes_gateway",
        "adapterConfig": {"managedProfile": True},
    }
    task = {
        "id": "task-1",
        "identifier": "CAM-1",
        "companyId": company_id,
        "assigneeAgentId": reviewer_id,
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = agent if self.path.startswith("/api/agents/") else task
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}"


def _mint_token(origin: str, username: str, password: str) -> str:
    auth = base64.b64encode(f"{username}:{password}".encode()).decode()
    payload = json.dumps(
        {
            "name": f"tok-{username}",
            "scopes": ["read:repository", "read:organization", "read:user"],
        }
    ).encode()
    req = urllib.request.Request(  # noqa: S310 -- loopback disposable Forgejo fixture
        f"{origin}/api/v1/users/{username}/tokens",
        data=payload,
        headers={
            "Authorization": f"Basic {auth}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 -- loopback only
        assert resp.status == 201
        return str(json.loads(resp.read())["sha1"])


def _setup_fixture(forge):
    org = "ev-org"
    users = ("ev-reviewer", "ev-outsider", "ev-lead")
    assert (
        forge.api("owner", "POST", "/orgs", {"username": org, "visibility": "private"})[
            0
        ]
        == 201
    )
    for user in users:
        payload = {
            "username": user,
            "email": f"{user}@example.invalid",
            "password": f"Pw-{user}-12345!",
            "must_change_password": False,
        }
        assert forge.api("owner", "POST", "/admin/users", payload)[0] == 201
    lead_token = _mint_token(forge.origin, "ev-lead", "Pw-ev-lead-12345!")
    for name, private in (("priv", True), ("pubinpriv", False)):
        body = {"name": name, "private": private, "auto_init": True}
        assert forge.api("owner", "POST", f"/orgs/{org}/repos", body)[0] == 201
    assert (
        forge.api(
            "owner",
            "PUT",
            f"/repos/{org}/priv/collaborators/ev-lead",
            {"permission": "read"},
        )[0]
        == 204
    )
    team_status, team = forge.api(
        "owner",
        "POST",
        f"/orgs/{org}/teams",
        {
            "name": "code-only",
            "permission": "read",
            "includes_all_repositories": False,
            "units_map": {"repo.code": "read"},
        },
    )
    assert team_status == 201
    assert forge.api("owner", "PUT", f"/teams/{team['id']}/repos/{org}/priv")[0] == 204
    assert (
        forge.api("owner", "PUT", f"/teams/{team['id']}/members/ev-reviewer")[0] == 204
    )
    return org, forge.tokens["owner"], lead_token


def test_evidence_access_against_real_forgejo(forge, monkeypatch, capsys):
    org, owner_token, lead_token = _setup_fixture(forge)
    owner_client = ForgejoClient(forge.origin, owner_token)
    lead_client = ForgejoClient(forge.origin, lead_token)

    admin_check = ForgejoAccess(owner_client, "ev-reviewer")
    assert admin_check.access(f"{org}/priv", unit="repo.code")[0] == YES
    assert admin_check.access(f"{org}/priv", unit="repo.pulls")[0] == NO
    outsider_check = ForgejoAccess(owner_client, "ev-outsider")
    assert outsider_check.access(f"{org}/priv", unit="repo.code")[0] == NO
    assert outsider_check.access(f"{org}/pubinpriv", unit="repo.code")[0] == NO

    lead_check = ForgejoAccess(lead_client, "ev-reviewer")
    lead_status, reason = lead_check.access(f"{org}/priv", unit="repo.code")
    assert lead_status == UNKNOWN, reason

    status, branches = forge.api("owner", "GET", f"/repos/{org}/priv/branches")
    assert status == 200
    assert branches
    commit_sha = branches[0]["commit"]["id"]

    server, pc_url = _paperclip_server("rev-1", "comp-1")
    try:
        monkeypatch.setenv("PAPERCLIP_API_URL", pc_url)
        monkeypatch.setenv("PAPERCLIP_API_KEY", "dummy-key")
        monkeypatch.setenv("CAMPO_FORGEJO_TOKEN", owner_token)
        rc = evidence.main(
            [
                "--reviewer",
                "rev-1",
                "--reviewer-login",
                "ev-outsider",
                "--task",
                "CAM-1",
                "--mode",
                "verify",
                "--git-url",
                forge.origin,
                "--ref",
                f"forgejo:{org}/priv@{commit_sha}",
                "--format",
                "json",
            ]
        )
        assert rc == 1
        assert json.loads(capsys.readouterr().out)["rows"][0]["readable"] == NO

        monkeypatch.setenv("CAMPO_FORGEJO_TOKEN", lead_token)
        rc_lead = evidence.main(
            [
                "--reviewer",
                "rev-1",
                "--reviewer-login",
                "ev-reviewer",
                "--task",
                "CAM-1",
                "--mode",
                "verify",
                "--git-url",
                forge.origin,
                "--ref",
                f"forgejo:{org}/priv@{commit_sha}",
                "--format",
                "json",
            ]
        )
        assert rc_lead == 0
        out_lead = json.loads(capsys.readouterr().out)
        assert out_lead["rows"][0]["readable"] == UNKNOWN
        assert out_lead["preliminary"] is True
    finally:
        server.shutdown()
        server.server_close()
