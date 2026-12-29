"""Tests for the campo-merge Forgejo account, allowlist and timer lifecycle (CAM-79)."""

from pathlib import Path
from typing import Any, cast

import pytest

from control_plane.sandbox import delivery, merger, organization
from control_plane.sandbox.services import ApiError


class Server:
    """A fake Forgejo admin API for the account and branch protection."""

    def __init__(self):
        self.users, self.tokens, self.rules = (
            {},
            {},
            {
                "enable_merge_whitelist": True,
                "merge_whitelist_usernames": ["owner"],
                "merge_whitelist_teams": [],
                "block_on_official_review_requests": False,
            },
        )
        self.calls, self.collaborators, self.origin = [], {}, "http://f"

    def object(self, path):
        result = self.call(path)
        assert isinstance(result, dict)
        return result

    def call(self, path, body=None, *, method=None, form=False):  # noqa: C901
        self.calls.append((method or ("GET" if body is None else "POST"), path, body))
        if path == "/api/v1/users/campo-merge":
            if "campo-merge" not in self.users:
                raise ApiError(path, 404)
            return self.users["campo-merge"]
        if path == "/api/v1/admin/users":
            self.users[body["username"]] = {
                "login": body["username"],
                "is_admin": False,
            }
            return {}
        if path == "/api/v1/admin/users/campo-merge":
            self.users["campo-merge"]["prohibit_login"] = body["prohibit_login"]
            if "password" in body:
                self.users["campo-merge"]["password"] = body["password"]
            return {}
        if path == "/api/v1/user":
            return self.users["campo-merge"]
        if path.endswith("/collaborators/campo-merge"):
            self.collaborators[path] = body
            return None
        if path == "/api/v1/users/campo-merge/tokens" and body is None:
            return [{"id": i, **row} for i, row in self.tokens.items()]
        if path == "/api/v1/users/campo-merge/tokens":
            token_id = max(self.tokens, default=0) + 1
            self.tokens[token_id] = {
                "token_last_eight": "secret-token"[-8:],
                "name": body["name"],
                "scopes": list(body["scopes"]),
            }
            self.scopes = body["scopes"]
            return {"sha1": "secret-token"}
        if "/tokens/" in path:
            self.tokens.pop(int(path.rsplit("/", 1)[1]))
            return None
        if "/branch_protections/main" in path:
            if method == "PATCH":
                self.rules.update(body)
            return self.rules
        raise AssertionError(path)


@pytest.fixture
def server(monkeypatch):
    fake = Server()
    monkeypatch.setattr(merger, "_login", lambda forge, password: fake)
    return fake


def private(tmp_path):
    (tmp_path / "delivery").mkdir()
    return tmp_path


def test_enabling_makes_a_non_admin_account_with_two_scopes_and_write(server, tmp_path):
    root = private(tmp_path)
    merger.enable(root / "delivery", server, "campo")
    assert server.users["campo-merge"]["is_admin"] is False
    assert server.scopes == ["write:repository", "read:issue", "read:user"]
    assert next(iter(server.collaborators.values())) == {"permission": "write"}
    token = root / "delivery" / "merge.token"
    assert token.read_text() == "secret-token"
    assert token.stat().st_mode & 0o777 == 0o600
    merger.enable(root / "delivery", server, "campo")
    assert len(server.tokens) == 1


def test_enabling_adds_the_merger_to_the_allowlist_and_never_to_approvals(
    server, tmp_path
):
    root = private(tmp_path)
    merger.enable(root / "delivery", server, "campo")
    merger.protect(server, "campo", root)
    assert server.rules["merge_whitelist_usernames"] == ["owner", "campo-merge"]
    assert server.rules["block_on_official_review_requests"] is True
    assert not any("approvals_whitelist" in str(call[2]) for call in server.calls)


def test_disabling_removes_the_allowlist_entry_token_and_login_but_keeps_the_account(
    server, tmp_path
):
    root = private(tmp_path)
    merger.enable(root / "delivery", server, "campo")
    merger.protect(server, "campo", root)
    (root / "delivery" / "merge.token").unlink()
    merger.protect(server, "campo", root)
    merger.disable(root / "delivery", server)
    assert server.rules["merge_whitelist_usernames"] == ["owner"]
    assert not server.tokens
    assert "campo-merge" in server.users
    assert server.users["campo-merge"]["prohibit_login"] is True
    assert not (root / "delivery" / "merge.token").exists()


def test_disabling_with_no_account_creates_nothing(server, tmp_path):
    root = private(tmp_path)
    merger.disable(root / "delivery", server)
    assert not server.users
    assert all(call[0] == "GET" for call in server.calls)


def test_protect_without_a_merger_allows_only_the_owner(server):
    organization.protect(server, "campo")
    assert server.rules["merge_whitelist_usernames"] == ["owner"]


def test_a_preserved_allowlist_keeps_the_operators_names_and_only_moves_the_merger():
    server: Any = Server()
    server.rules["merge_whitelist_usernames"] = ["owner", "alice", "campo-merge"]
    organization.protect(cast(Any, server), "campo", preserve=True)
    assert server.rules["merge_whitelist_usernames"] == ["owner", "alice"]
    organization.protect(
        cast(Any, server), "campo", preserve=True, merger="campo-merge"
    )
    assert server.rules["merge_whitelist_usernames"] == [
        "owner",
        "alice",
        "campo-merge",
    ]


def test_apply_merge_turns_the_timer_and_the_account_on_then_fully_off(
    server, tmp_path, monkeypatch
):
    from control_plane.sandbox import install, team

    (tmp_path / "private").mkdir()
    root = private(tmp_path / "private")
    units = tmp_path / "units"
    units.mkdir()
    (root / "delivery" / "delivery.env").write_text(
        "PAPERCLIP_API_URL=u\nPAPERCLIP_API_KEY=k\nCAMPO_GIT_TOKEN=r\n"
    )
    ran = []
    monkeypatch.setattr(install, "run", lambda *a, **k: ran.append(a))
    monkeypatch.setattr(team, "admitted_repository", lambda d: "campo")
    options = delivery.Options.__new__(delivery.Options)
    monkeypatch.setattr(delivery.Options, "merge_command", lambda self: "/bin/true")
    conf = {"enabled": True, "autonomous_merge": True}
    assert delivery.apply_merge(conf, root, options, units, lambda: server) == "enabled"
    assert server.rules["merge_whitelist_usernames"] == ["owner", "campo-merge"]
    env = (root / "delivery" / "delivery-merge.env").read_text()
    assert "CAMPO_MERGE_TOKEN=secret-token" in env
    assert "CAMPO_GIT_TOKEN" not in env
    assert ("sudo", "systemctl", "enable", "--now", delivery.MERGE_TIMER) in ran
    off = {"enabled": True, "autonomous_merge": False}
    (units / delivery.MERGE_TIMER).write_text("")
    assert delivery.apply_merge(off, root, options, units, lambda: server) == "disabled"
    assert server.rules["merge_whitelist_usernames"] == ["owner"]
    assert not server.tokens
    assert server.users["campo-merge"]["prohibit_login"] is True
    assert not (root / "delivery" / "delivery-merge.env").exists()
    assert not (root / "delivery" / "merge.token").exists()
    assert ("sudo", "systemctl", "disable", "--now", delivery.MERGE_TIMER) in ran


def test_protect_refuses_when_block_on_official_review_requests_does_not_stick():
    class DroppingServer(Server):
        def call(self, path, body=None, *, method=None, form=False):
            if path.endswith("/branch_protections/main") and method == "PATCH":
                filtered = {
                    k: v
                    for k, v in (body or {}).items()
                    if k != "block_on_official_review_requests"
                }
                return super().call(path, filtered, method=method, form=form)
            return super().call(path, body, method=method, form=form)

    srv: Any = DroppingServer()
    with pytest.raises(RuntimeError, match="did not take effect"):
        organization.protect(srv, "campo", merger="campo-merge")


def test_disable_succeeds_when_delivery_directory_does_not_exist(tmp_path):
    """Disabling when campo-merge exists in Forgejo but no local delivery dir exists."""
    srv: Any = Server()
    srv.users["campo-merge"] = {"login": "campo-merge", "prohibit_login": False}
    missing_dir = tmp_path / "delivery"
    merger.disable(missing_dir, srv)
    assert srv.users["campo-merge"]["prohibit_login"] is True
    assert not missing_dir.exists()


def test_reenabling_existing_account_syncs_missing_local_password(
    monkeypatch, tmp_path
):
    """Re-enabling an existing Forgejo merger account must sync a fresh local password."""
    srv = Server()
    srv.users["campo-merge"] = {
        "login": "campo-merge",
        "is_admin": False,
        "prohibit_login": True,
        "password": "stale-password",
    }

    def checked_login(_forge, password):
        if srv.users["campo-merge"]["password"] != password:
            raise ApiError("/api/v1/user", 401)
        return srv

    monkeypatch.setattr(merger, "_login", checked_login)
    root = private(tmp_path)
    merger.enable(root / "delivery", cast(Any, srv), "campo")
    local_password = (root / "delivery" / merger.PASSWORD).read_text().strip()
    assert srv.users["campo-merge"]["password"] == local_password
    assert srv.users["campo-merge"]["prohibit_login"] is False
    assert (root / "delivery" / merger.TOKEN).read_text() == "secret-token"


def test_enabling_rotates_existing_token_missing_required_scopes(server, tmp_path):
    """Legacy tokens lacking `read:issue` must be revoked and reissued on enable."""
    root = private(tmp_path)
    token = root / "delivery" / "merge.token"
    token.write_text("legacy-token")
    token.chmod(0o600)
    server.users["campo-merge"] = {
        "login": "campo-merge",
        "is_admin": False,
        "prohibit_login": False,
    }
    legacy = {
        "name": merger.TOKEN_NAME,
        "token_last_eight": token.read_text()[-8:],
        "scopes": ["write:repository", "read:user"],
    }
    server.tokens[1] = legacy
    merger.enable(root / "delivery", server, "campo")
    assert ("DELETE", "/api/v1/users/campo-merge/tokens/1", None) in server.calls
    assert server.tokens[1] is not legacy
    assert len(server.tokens) == 1
    assert server.scopes == ["write:repository", "read:issue", "read:user"]
    assert token.read_text() == "secret-token"
    assert token.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("failure", ["lost response", "failed save"])
def test_retry_after_interrupted_rotation(server, tmp_path, monkeypatch, failure):
    token = tmp_path / merger.TOKEN
    token.write_text("legacy-token")
    server.tokens[1] = {
        "name": merger.TOKEN_NAME,
        "token_last_eight": token.read_text()[-8:],
        "scopes": ["write:repository", "read:user"],
    }
    call = server.call
    write = Path.write_text

    def lose_response(*args, **kwargs):
        result = call(*args, **kwargs)
        if isinstance(result, dict) and "sha1" in result:
            raise TimeoutError(failure)
        return result

    def fail_save(path, value):
        if path == token:
            raise OSError(failure)
        return write(path, value)

    with monkeypatch.context() as patch:
        if failure == "lost response":
            patch.setattr(server, "call", lose_response)
        else:
            patch.setattr(Path, "write_text", fail_save)
        with pytest.raises(OSError, match=failure):
            merger.enable(tmp_path, server, "campo")

    orphan = server.tokens[1]
    assert orphan["scopes"] == merger.SCOPES
    assert token.read_text() == "legacy-token"
    merger.enable(tmp_path, server, "campo")
    assert server.tokens[1] is not orphan
    assert token.read_text() == "secret-token"
    live = server.tokens[1]
    merger.enable(tmp_path, server, "campo")
    assert server.tokens[1] is live
