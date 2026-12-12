"""Check execution verifier and runner enrollment against a Forgejo API double."""

import argparse
import io
import json
from typing import Any, cast

import pytest

from control_plane.sandbox import actions, forge, runner_enroll, runner_vm
from control_plane.sandbox.services import ApiError


class FakeForge:
    """A Forgejo API double with just the routes enrollment uses."""

    origin = "http://127.0.0.1:3000"

    def __init__(
        self, *, verifier: dict[str, Any] | None = None, permission: str = "none"
    ) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.user = verifier
        self.permission = permission
        self.tokens = [{"id": 7, "name": "old"}]
        self.runners = [
            {"id": 3, "name": "old-runner", "labels": [], "status": "offline"}
        ]
        self.secrets: dict[str, str] = {}
        self.authenticated: list[str] = []

    def authenticate(self, user: str, _password: str) -> None:
        self.authenticated.append(user)

    def object(self, path: str) -> dict[str, Any]:
        result = self.call(path)
        assert isinstance(result, dict)
        return result

    def call(self, path: str, body: Any = None, *, method: str | None = None) -> Any:  # noqa: C901, PLR0912
        method = method or ("GET" if body is None else "POST")
        self.calls.append((method, path, body))
        repo = "/api/v1/repos/owner/demo"
        if path == "/api/v1/users/campo-verifier" and method == "GET":
            if self.user is None:
                raise ApiError(path, 404)
            return self.user
        if path == "/api/v1/admin/users" and method == "POST":
            self.user = {"login": body["username"], "full_name": body["full_name"]}
            return self.user
        if path == f"{repo}/collaborators/campo-verifier/permission":
            return {"permission": self.permission}
        if path == "/api/v1/users/campo-verifier/tokens":
            if method == "GET":
                return list(self.tokens)
            token_id = 8 + len(self.tokens)
            self.tokens.append({"id": token_id})
            scope = body["scopes"][0].split(":", 1)[0]
            return {"id": token_id, "sha1": f"{scope}-token-value"}
        if path.startswith("/api/v1/users/campo-verifier/tokens/"):
            removed = int(path.rsplit("/", 1)[1])
            self.tokens = [t for t in self.tokens if t["id"] != removed]
            return None
        if path == f"{repo}/actions/runners" and method == "GET":
            return list(self.runners)
        if path == f"{repo}/actions/runners":
            index = len(self.calls)
            row = {"id": index, "uuid": f"u{index}", "token": f"t{index}"}
            self.runners.append(
                {"id": index, "name": body["name"], "labels": [], "status": "offline"}
            )
            return row
        if path.startswith(f"{repo}/actions/runners/"):
            self.runners = [
                r for r in self.runners if f"/{r['id']}" != path[len(repo) + 16 :]
            ]
            return None
        if path.startswith(f"{repo}/actions/secrets/"):
            if method == "DELETE":
                self.secrets.pop(path.rsplit("/", 1)[1], None)
            else:
                self.secrets[path.rsplit("/", 1)[1]] = body["data"]
            return None
        return None


def enrolled(
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeForge,
    action: str = "enroll",
    instance: str = "0a1b2c3d",
) -> dict[str, Any]:
    monkeypatch.setattr(runner_enroll, "Api", lambda _origin: fake)
    monkeypatch.setattr(
        runner_enroll,
        "repository",
        lambda api, alias, op: forge.Repository(api, alias, op, actions=True),
    )
    return runner_enroll.handle(
        cast(Any, fake),
        {"action": action, "alias": "demo", "operation": "op", "instance": instance},
    )


def test_enrollment_creates_the_verifier_and_stores_its_token_only_as_a_secret(
    monkeypatch,
):
    fake = FakeForge()
    result = enrolled(monkeypatch, fake)
    created = next(
        body for method, path, body in fake.calls if path == "/api/v1/admin/users"
    )
    assert created["username"] == "campo-verifier"
    assert created["full_name"] == runner_enroll.VERIFIER_NAME
    issued = [
        body
        for method, path, body in fake.calls
        if path == "/api/v1/users/campo-verifier/tokens" and method == "POST"
    ]
    assert [item["scopes"] for item in issued] == [
        ["write:repository"],
        ["read:repository"],
    ]
    assert all(
        item["repositories"] == [{"owner": "owner", "name": "demo"}] for item in issued
    )
    assert fake.secrets == {
        "VERIFIER_TOKEN": "write-token-value",
        "READ_TOKEN": "read-token-value",
    }
    assert len(fake.tokens) == 2
    assert all(token["id"] != 7 for token in fake.tokens)
    assert "write-token-value" not in json.dumps(result)
    assert "read-token-value" not in json.dumps(result)
    assert fake.authenticated == ["campo-verifier"]
    assert [runner["label"] for runner in result["runners"]] == list(actions.LABELS)
    assert [runner["name"] for runner in fake.runners] == [
        f"{label}-0a1b2c3d" for label in actions.LABELS
    ]


def test_enrollment_refuses_to_adopt_a_foreign_account(monkeypatch):
    fake = FakeForge(verifier={"login": "campo-verifier", "full_name": "Somebody"})
    with pytest.raises(RuntimeError, match="refusing to adopt"):
        enrolled(monkeypatch, fake)
    assert fake.secrets == {}


@pytest.mark.parametrize("permission", ["admin", "owner"])
def test_the_verifier_cannot_be_an_admin_or_owner(monkeypatch, permission):
    fake = FakeForge(
        verifier={"login": "campo-verifier", "full_name": runner_enroll.VERIFIER_NAME},
        permission=permission,
    )
    with pytest.raises(RuntimeError, match="can't also be the execution verifier"):
        enrolled(monkeypatch, fake)
    assert fake.secrets == {}


def test_readiness_needs_both_lanes_online_with_their_own_labels(monkeypatch):
    fake = FakeForge()
    fake.runners = [
        {
            "id": 1,
            "name": "campo-offline-0a1b2c3d",
            "labels": ["campo-offline"],
            "status": "idle",
        },
        {
            "id": 2,
            "name": "campo-lan-0a1b2c3d",
            "labels": [{"name": "campo-lan"}],
            "status": "active",
        },
    ]
    assert enrolled(monkeypatch, fake, "status")["ready"] is True
    fake.runners[1]["status"] = "offline"
    assert enrolled(monkeypatch, fake, "status")["ready"] is False
    fake.runners[1] |= {"status": "idle", "labels": ["ubuntu-latest"]}
    assert enrolled(monkeypatch, fake, "status")["ready"] is False
    fake.runners[1]["labels"] = ["campo-lan"]
    fake.runners.append(
        {"id": 9, "name": "stray", "labels": ["campo-lan"], "status": "idle"}
    )
    assert enrolled(monkeypatch, fake, "status")["ready"] is False


def test_withdraw_removes_registrations_secret_and_tokens(monkeypatch):
    fake = FakeForge(
        verifier={"login": "campo-verifier", "full_name": runner_enroll.VERIFIER_NAME}
    )
    fake.secrets = {"VERIFIER_TOKEN": "x", "READ_TOKEN": "y"}
    enrolled(monkeypatch, fake, "withdraw")
    assert (fake.runners, fake.secrets, fake.tokens) == ([], {}, [])


def test_enrollment_requests_are_strict(monkeypatch, capsys):
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps(
                {
                    "action": "enroll",
                    "alias": "demo",
                    "operation": "op",
                    "instance": "x",
                    "port": 3000,
                }
            )
        ),
    )
    with pytest.raises(ValueError, match="instance"):
        runner_enroll.main()
    monkeypatch.setattr(
        "sys.stdin", io.StringIO(json.dumps({"action": "enroll", "token": "x"}))
    )
    with pytest.raises(ValueError, match="Invalid"):
        runner_enroll.main()


def test_enrollment_rejects_a_repository_that_is_not_opted_in(monkeypatch):
    monkeypatch.setattr(
        forge,
        "admission",
        lambda api, alias, op, importing: forge.Repository(
            api, alias, op, actions=False
        ),
    )
    with pytest.raises(RuntimeError, match="not opted in"):
        runner_enroll.repository(cast(Any, FakeForge()), "demo", "op")


def test_runner_create_refuses_without_kvm(monkeypatch):
    monkeypatch.setattr("sys.platform", "darwin")
    with pytest.raises(RuntimeError, match="Runner VMs require an x86-64 Linux host"):
        runner_vm.create(cast(Any, object()), argparse.Namespace())


def test_dispatch_runs_the_default_workflow_on_main_without_a_push(monkeypatch):
    """The first check runs on the head of main, with no commit to push."""
    fake = FakeForge()
    result = enrolled(monkeypatch, fake, "dispatch")
    assert result == {"dispatched": True, "branch": "main"}
    assert (
        "POST",
        "/api/v1/repos/owner/demo/actions/workflows/check.yml/dispatches",
        {"ref": "main"},
    ) in fake.calls


def test_the_dispatch_workflow_and_branch_are_not_the_requests_choice(monkeypatch):
    """The workflow file and the ref are module constants, not request input."""
    fake = FakeForge()
    monkeypatch.setattr(runner_enroll, "Api", lambda _origin: fake)
    monkeypatch.setattr(
        runner_enroll,
        "repository",
        lambda api, alias, op: forge.Repository(api, alias, op, actions=True),
    )
    runner_enroll.handle(
        cast(Any, fake),
        {
            "action": "dispatch",
            "alias": "demo",
            "operation": "op",
            "instance": "0a1b2c3d",
            "workflow": "evil.yml",
            "branch": "evil",
        },
    )
    paths = [path for _method, path, _body in fake.calls]
    assert paths == ["/api/v1/repos/owner/demo/actions/workflows/check.yml/dispatches"]
