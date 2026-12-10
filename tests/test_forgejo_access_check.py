"""The access check passes a correct grant and names the role and capability if not."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from control_plane.forgejo_access import check

REPO = "fixture-org/project"
LOGIN = "pc-dev"


class Forge:
    """Answers like Forgejo for each role's token. Tests break one grant at a time."""

    def __init__(self) -> None:
        self.tokens = {"dev-token": "developer", "rev-token": "reviewer"}
        self.scopes = {"developer": True, "reviewer": True}
        self.logins = {"developer": LOGIN, "reviewer": "pc-rev"}
        self.merge: set[str] = set()
        self.own_pr_approved = False
        self.requests: list[tuple[str, str]] = []

    def request(self, method: str, path: str, token: str) -> tuple[int, object]:
        self.requests.append((method, path))
        role = self.tokens.get(token)
        if role is None:
            return 401, {}
        path = path.removeprefix("/api/v1")
        if path == "/user":
            return 200, {"login": self.logins[role]}
        if path.startswith(f"/repos/{REPO}/issues/comments/"):
            return (404, {}) if self.scopes[role] else (403, {})
        if path.startswith(f"/repos/{REPO}/pulls?"):
            return 200, [{"number": 7, "user": {"login": self.logins["developer"]}}]
        if path.endswith("/reviews"):
            return (200, {}) if self.own_pr_approved else (422, {})
        if path.endswith("/branches/main"):
            return 200, {"user_can_push": False, "user_can_merge": role in self.merge}
        if path == f"/repos/{REPO}":
            return 200, {
                "permissions": {
                    "pull": True,
                    "push": role == "developer",
                    "admin": False,
                }
            }
        return 404, {}


@pytest.fixture
def forge():
    fixture = Forge()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def dispatch(self):
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            token = self.headers.get("Authorization", "").removeprefix("token ")
            status, body = fixture.request(self.command, self.path, token)
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        do_GET = do_POST = do_PATCH = dispatch

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield fixture, f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def run(origin, tokens=("dev-token", "rev-token"), *, probe_own_approval=False):
    dev, rev = tokens
    return check.check_roles(
        origin,
        REPO,
        {"developer": (dev, LOGIN), "reviewer": (rev, None)},
        probe_own_approval=probe_own_approval,
    )


def test_correct_grants_pass_and_default_run_never_posts_reviews(forge):
    fixture, origin = forge
    assert run(origin) == []
    assert {m for m, _ in fixture.requests} <= {"GET", "PATCH"}
    assert all("/issues/comments/" in p for m, p in fixture.requests if m != "GET")
    assert not any(p.endswith("/reviews") for _, p in fixture.requests)


def test_removed_scope_names_the_role_and_capability(forge):
    fixture, origin = forge
    fixture.scopes["reviewer"] = False
    [finding] = run(origin)
    assert (finding.role, finding.capability) == ("reviewer", "comment")
    assert "reviewer" in str(finding)
    assert "comment" in str(finding)


def test_merge_rights_name_the_role_and_capability(forge):
    fixture, origin = forge
    fixture.merge.add("reviewer")
    [finding] = run(origin)
    assert (finding.role, finding.capability) == ("reviewer", "merge-refused")


def test_removed_token_names_the_role(forge):
    _, origin = forge
    [finding] = run(origin, ("dev-token", None))
    assert (finding.role, finding.capability) == ("reviewer", "credential")
    [finding] = run(origin, ("revoked", "rev-token"))
    assert (finding.role, finding.capability) == ("developer", "read")


def test_own_pr_approval_must_be_refused_when_opted_in(forge):
    fixture, origin = forge
    fixture.own_pr_approved = True
    # Default run does not POST a review even when self-approval is misconfigured.
    assert run(origin) == []
    assert not any(m == "POST" for m, _ in fixture.requests)
    [finding] = run(origin, probe_own_approval=True)
    assert (finding.role, finding.capability) == (
        "developer",
        "approve-own-pr-refused",
    )


def test_command_exit_codes(forge, tmp_path, capsys):
    fixture, origin = forge
    files = {}
    for role, value in (("developer", "dev-token"), ("reviewer", "rev-token")):
        path = tmp_path / role
        path.write_text(value)
        path.chmod(0o600)
        files[role] = path
    args = ["--origin", origin, "--repository", REPO]
    for role, path in files.items():
        args += ["--role", f"{role}={path}"]
    assert check.main(args) == 0
    fixture.merge.add("developer")
    assert check.main(args) == 1
    assert "FAIL role=developer capability=merge-refused" in capsys.readouterr().out
    missing = Path(tmp_path / "gone")
    assert check.main([*args[:4], "--role", f"reviewer={missing}"]) == 1
    assert "role=reviewer capability=credential" in capsys.readouterr().out


def test_a_token_that_belongs_to_someone_else_is_named_and_never_approves(forge):
    """Forgejo refuses only self-approval, so probing with another account's token
    would create a real APPROVED review. The check names the mismatch and doesn't POST."""
    fixture, origin = forge
    found = check.check_roles(
        origin, REPO, {"developer": ("rev-token", LOGIN)}, probe_own_approval=True
    )
    assert [(f.role, f.capability) for f in found if f.capability == "credential"] == [
        ("developer", "credential")
    ]
    assert "pc-rev" in str(found[-1]) or any("pc-rev" in f.detail for f in found)
    assert not [r for r in fixture.requests if r[0] == "POST"]


def test_the_default_check_never_calls_user_or_reviews(forge):
    """Real Forgejo answers GET /user with 403 for these tokens, so the read-only
    default must not send it, and must not send any review."""
    fixture, origin = forge
    assert run(origin) == []
    assert not [p for _, p in fixture.requests if p.endswith(("/user", "/reviews"))]
