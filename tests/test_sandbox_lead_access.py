"""Check which Paperclip identity can receive the standing lead's credential."""

import json
from unittest.mock import Mock, call

import pytest

from control_plane.sandbox import (
    board,
    board_chat,
    delivery,
    guest,
    install,
    lead_access,
    managed_models,
    organization,
    repository_access,
    team,
    tool_delivery,
)


@pytest.mark.parametrize(
    ("identity", "allowed"),
    [
        (("lead", "hermes_gateway", "ready"), True),
        (("teammate", "hermes_gateway", "ready"), False),
        (("lead", "hermes_local", "ready"), False),
        (("lead", "hermes_gateway", "provisioning"), False),
    ],
)
def test_standing_key_requires_the_ready_gateway_project_lead(
    tmp_path, monkeypatch, identity, allowed
):
    project_lead, adapter, state = identity
    directory = tmp_path / "team"
    directory.mkdir()
    policy = {
        "paperclipApiUrl": "http://127.0.0.1:8000",
        "companyId": "company",
        "projectId": "project",
    }
    (directory / team.POLICY).write_text(json.dumps(policy))
    (directory / "forgejo-agent-access.json").write_text("{}")
    lead = Mock(headers={})
    lead.object.return_value = {"id": "lead"}
    monkeypatch.setattr(lead_access, "Api", Mock(return_value=lead))
    owner = Mock()
    owner.object.side_effect = [
        {
            "id": "lead",
            "companyId": "company",
            "adapterType": adapter,
            "adapterConfig": {"apiBaseUrl": "https://campo-hermes:8443"},
            "lifecycleState": state,
        },
        {"leadAgentId": project_lead},
    ]
    monkeypatch.setattr(team, "paperclip_owner", Mock(return_value=owner))
    access = Mock()
    access.read_secret.return_value = b"fixture"
    access.uuid.side_effect = str
    access.Enrollment.approved.return_value.repository = f"{team.ORGANIZATION}/demo"
    monkeypatch.setattr(lead_access, "import_module", Mock(return_value=access))
    access.Reconciler.return_value.git_config = "[credential]"
    container = Mock(return_value="fixture")
    monkeypatch.setattr(lead_access, "container", container)
    docker = Mock(return_value="")
    monkeypatch.setattr(lead_access, "docker", docker)
    forge = Mock(origin="http://127.0.0.1:3000")

    if allowed:
        lead_access.enroll(directory, forge, "demo")
        access.Enrollment.approved.assert_called_once_with(
            {}, "company", "project", "lead", "developer"
        )
        access.Reconciler.return_value.enroll_credential.assert_called_once()
        # The lead gets the same Git credential helper config as hired agents.
        assert docker.call_args.kwargs["data"] == "[credential]"
        # It lands in the profile the lead runs as (campo-agent), where the token is
        # stored, not the profile named by the Paperclip agent id.
        assert docker.call_args.args[-1] == (
            "/opt/data/profiles/campo-agent/home/.gitconfig"
        )
        assert access.Reconciler.call_args.args[-1] == team.GIT_ORIGIN
    else:
        with pytest.raises(
            RuntimeError, match="not bound to the standing Hermes gateway"
        ):
            lead_access.enroll(directory, forge, "demo")
        access.read_secret.assert_called_once_with(str(tmp_path / "paperclip-lead-key"))
        access.Enrollment.approved.assert_not_called()
        access.Reconciler.assert_not_called()
        container.assert_not_called()

    lead.object.assert_called_once_with("/api/agents/me")
    assert owner.object.call_args_list == [
        call("/api/agents/lead"),
        call("/api/projects/project"),
    ]


def test_model_only_re_enrolls_standing_lead_when_repo_admitted(tmp_path, monkeypatch):
    from control_plane.sandbox import guest as guest_ops
    from control_plane.sandbox import install, settings

    private = tmp_path / "private"
    state = tmp_path / "state"
    monkeypatch.setattr(install, "PRIVATE", private)
    monkeypatch.setattr(install, "STATE", state)
    private.mkdir()
    team_dir = private / "team"
    team_dir.mkdir()
    (team_dir / "hermes-profile-policy.json").write_text("{}")
    profile = state / "hermes/profiles" / install.PROFILE
    profile.mkdir(parents=True)
    variables = {
        "stack_components": {
            "forgejo": {"endpoint": "http://127.0.0.1:41234"},
            "hermes": {"roles": [{"name": install.PROFILE, "configuration": {}}]},
        },
        "stack_sensitive": {"hermes": {}},
    }
    settings.atomic_json(
        private / "inventory.json",
        {"all": {"children": {"agent_stack": {"hosts": {"localhost": variables}}}}},
    )
    monkeypatch.setattr(install, "guarded_network", lambda **kw: None)
    monkeypatch.setattr(guest_ops, "configure_models", lambda *a, **kw: None)
    monkeypatch.setattr(guest_ops, "verify", lambda *a, **kw: None)
    order: list[object] = []
    monkeypatch.setattr(install, "play", lambda *a, **kw: order.append("play"))
    monkeypatch.setattr(team, "admitted_repository", lambda directory: "demo")
    monkeypatch.setattr(
        lead_access,
        "enroll",
        lambda directory, server, repo: order.append(
            ("enroll", directory, server.origin, repo)
        ),
    )

    guest_ops.model_only(
        {"model": {"name": "gpt-6.2-sol", "port": 19439, "transport": "responses"}}
    )

    assert order == ["play", ("enroll", team_dir, "http://127.0.0.1:41234", "demo")]


def test_vault_only_re_enrolls_standing_lead_when_repo_admitted(tmp_path, monkeypatch):
    from control_plane.sandbox import approvals, install, settings, vault
    from control_plane.sandbox import guest as guest_ops

    private = tmp_path / "private"
    state = tmp_path / "state"
    monkeypatch.setattr(install, "PRIVATE", private)
    monkeypatch.setattr(install, "STATE", state)
    private.mkdir()
    team_dir = private / "team"
    team_dir.mkdir()
    (team_dir / "hermes-profile-policy.json").write_text("{}")
    model = {"name": "gpt-6.2-sol", "port": 19439, "transport": "responses"}
    settings.atomic_json(private / "verified-model.json", model)
    variables = {
        "stack_components": {
            "forgejo": {"endpoint": "http://127.0.0.1:41234"},
            "hermes": {
                "approvals": approvals.DEFAULT,
                "roles": [{"name": install.PROFILE, "configuration": {}}],
            },
        },
        "stack_sensitive": {"hermes": {}},
    }
    settings.atomic_json(
        private / "inventory.json",
        {"all": {"children": {"agent_stack": {"hosts": {"localhost": variables}}}}},
    )
    monkeypatch.setattr(vault, "set_inventory", lambda *a, **kw: None)
    monkeypatch.setattr(vault, "update_workers", lambda *a, **kw: None)
    monkeypatch.setattr(vault, "worker_path", lambda *a, **kw: None)
    monkeypatch.setattr(guest_ops, "apply_slot_settings", lambda *a, **kw: None)
    monkeypatch.setattr(guest_ops, "configure_packages", lambda *a, **kw: False)
    monkeypatch.setattr(install, "read_model_key", lambda: None)
    monkeypatch.setattr(install, "saved_model_routes", lambda: ({"default": model}, {}))
    monkeypatch.setattr(guest_ops, "verify", lambda *a, **kw: order.append("verify"))
    order: list[object] = []
    monkeypatch.setattr(install, "play", lambda *a, **kw: order.append("play"))
    monkeypatch.setattr(team, "admitted_repository", lambda directory: "demo")
    monkeypatch.setattr(
        lead_access,
        "enroll",
        lambda directory, server, repo: order.append(
            ("enroll", directory, server.origin, repo)
        ),
    )

    # Exercises the real model_only early-return path (models unchanged): only
    # vault_only runs the hermes play, so vault_only must re-enroll once.
    guest_ops.vault_only({"model": model})

    assert order == [
        "play",
        ("enroll", team_dir, "http://127.0.0.1:41234", "demo"),
        "verify",
    ]


def test_access_module_imports_reconciler():
    import importlib

    module = importlib.import_module(lead_access.ACCESS_MODULE)
    assert callable(module.read_secret)
    assert callable(module.uuid)


def test_sign_in_paperclip_retries_http_429(monkeypatch):
    import time

    import pytest

    from control_plane.sandbox import services

    sleeps: list[float] = []
    attempts = 0

    class StubApi(services.Api):
        def call(self, path, body=None, *, method=None, form=False):
            nonlocal attempts
            assert path == "/api/auth/sign-in/email"
            attempts += 1
            if attempts == 1:
                raise services.ApiError(path, 429, retry_after=2.5)
            return {}

    monkeypatch.setattr(time, "sleep", sleeps.append)
    services.sign_in_paperclip(
        StubApi("http://127.0.0.1:1"), "owner@example.test", "pw"
    )
    assert attempts == 2
    assert sleeps == [2.5]

    class Always429(services.Api):
        def call(self, path, body=None, *, method=None, form=False):
            raise services.ApiError(path, 429, retry_after=1.0)

    sleeps.clear()
    with pytest.raises(services.ApiError, match="HTTP 429"):
        services.sign_in_paperclip(
            Always429("http://127.0.0.1:1"), "owner@example.test", "pw"
        )
    assert sleeps == [1.0, 1.0]


def test_re_enroll_reuses_passed_owner_session(tmp_path, monkeypatch):
    from control_plane.sandbox import install, services

    private = tmp_path / "private"
    team_dir = private / "team"
    team_dir.mkdir(parents=True)
    (team_dir / team.POLICY).write_text("{}")
    monkeypatch.setattr(team, "admitted_repository", lambda directory: "demo")
    seen: list[object] = []
    sentinel = services.Api("http://127.0.0.1:1")
    monkeypatch.setattr(
        lead_access,
        "enroll",
        lambda directory, server, repo, **kw: seen.append(kw.get("owner")),
    )
    monkeypatch.setattr(install, "PRIVATE", private)
    lead_access.re_enroll(private, "http://127.0.0.1:41234", owner=sentinel)
    assert seen == [sentinel]


def test_api_call_parses_429_headers_through_sign_in_paperclip(monkeypatch):
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import pytest

    from control_plane.clients import paperclip as pc
    from control_plane.sandbox import services

    responses: list[tuple[int, dict[str, str], bytes]] = [
        (429, {"Retry-After": "2.5"}, b"{}"),
        (429, {"X-Retry-After": "99"}, b"{}"),
        (200, {}, b"{}"),
    ]
    sleeps: list[float] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            code, hdrs, raw = responses.pop(0)
            self.send_response(code)
            for k, v in hdrs.items():
                self.send_header(k, v)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    monkeypatch.setattr(time, "sleep", sleeps.append)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        api = services.Api(f"http://127.0.0.1:{httpd.server_port}")
        services.sign_in_paperclip(api, "owner@example.test", "pw")
        assert sleeps == [2.5, pc.SIGN_IN_RATE_LIMIT_MAX_WAIT_SECONDS]

        responses[:] = [(429, {}, b"{}"), (429, {}, b"{}"), (429, {}, b"{}")]
        sleeps.clear()
        with pytest.raises(services.ApiError, match="HTTP 429"):
            services.sign_in_paperclip(api, "owner@example.test", "pw")
        assert sleeps == [
            pc.SIGN_IN_RATE_LIMIT_DEFAULT_WAIT_SECONDS,
            pc.SIGN_IN_RATE_LIMIT_DEFAULT_WAIT_SECONDS,
        ]
    finally:
        httpd.shutdown()
        httpd.server_close()


def fake_board_services(monkeypatch, private):
    """Stand in for the Paperclip, Zulip and deployment steps of board setup."""
    monkeypatch.setattr(team, "paperclip_owner", lambda *_args: Mock())
    monkeypatch.setattr(managed_models, "require_idle", lambda *_args: None)
    monkeypatch.setattr(managed_models, "apply_peer", lambda *_args: None)
    secretary = {board.SECRETARY: {"paperclip_agent_id": "secretary"}}
    monkeypatch.setattr(board, "roster", lambda *_args: secretary)
    monkeypatch.setattr(board, "Api", lambda *_args: Mock())
    monkeypatch.setattr(board, "zulip_owner", lambda *_args: None)
    accounts = {
        name: {"email": f"{name}@zulip.test", "key": "fixture"}
        for name in (board.SECRETARY, "service")
    }
    layout: tuple[dict[str, str], dict[str, dict[str, str]]] = ({}, accounts)
    monkeypatch.setattr(board, "chat_roster", lambda *_args: layout)
    monkeypatch.setattr(board, "connect_worker", lambda *_args: None)
    monkeypatch.setattr(board_chat, "profile_env", lambda *_args: {})
    monkeypatch.setattr(board, "stage_inputs", lambda *_args: private / "board")
    monkeypatch.setattr(board, "deploy", lambda *_args: None)


def board_apply_sandbox(tmp_path, monkeypatch):
    """Run apply with real board setup and enrollment; fake only outside services."""
    private = tmp_path / "private"
    directory = private / "team"
    directory.mkdir(parents=True)
    for name, value in (
        (team.POLICY, {"companyId": "company"}),
        (organization.SEED, {"peers": []}),
        ("organization-seeded.json", {}),
    ):
        (directory / name).write_text(json.dumps(value))
    (private / "hermes.env").write_text("ZULIP_OWNER_EMAIL=owner@example.test\n")
    (private / "zulip-password").write_text("fixture")
    lead_env: dict[str, str] = {"CAMPO_FORGEJO_TOKEN": "before-apply"}
    calls: list[str] = []
    inventory = {
        "stack_components": {
            "hermes": {"roles": [{}]},
            "zulip": {"endpoint": "https://zulip.test", "hostname": "zulip.test"},
        },
        "stack_sensitive": {"hermes": {}},
    }

    def play(*_args, **_kwargs):
        # Ansible writes the lead .env again from hermes.env, without the token.
        calls.append("play")
        lead_env.clear()

    def docker(*args, data=None):
        if lead_access.PROFILE_ENV not in args:
            return ""
        value = json.loads(data)
        if isinstance(value, str):
            lead_env["CAMPO_FORGEJO_TOKEN"] = value
        return json.dumps(lead_env.get("CAMPO_FORGEJO_TOKEN"))

    def reconciler_for(_directory, origin, _enrollment):
        calls.append(origin)
        return Mock(
            git_config="",
            enroll_credential=lambda read, store, **_kwargs: (
                read() or store("restored")
            ),
        )

    monkeypatch.setattr(install, "PRIVATE", private)
    monkeypatch.setattr(install, "play", play)
    monkeypatch.setattr(install, "save_inventory", lambda *_args: None)
    monkeypatch.setattr(install, "run", lambda *args: calls.append(args[2]))
    monkeypatch.setattr(guest, "model_only", lambda _request: None)
    monkeypatch.setattr(guest, "inventory", lambda: inventory)
    monkeypatch.setattr(repository_access, "aliases", lambda _directory: set())
    monkeypatch.setattr(tool_delivery, "reconcile", lambda *_args: None)
    monkeypatch.setattr(delivery, "apply_guest", lambda *_args: None)
    monkeypatch.setattr(team, "admitted_repository", lambda _directory: "app")
    fake_board_services(monkeypatch, private)
    monkeypatch.setattr(lead_access, "grant", lambda *_a, **_k: Mock(version=1))
    monkeypatch.setattr(lead_access, "reconciler_for", reconciler_for)
    monkeypatch.setattr(lead_access, "container", lambda *_args: "lead")
    monkeypatch.setattr(lead_access, "docker", docker)

    def apply(requested):
        request = {"ports": {"forgejo": 33689}, "board": requested}
        guest.apply_sandbox("model", request)

    return apply, private, lead_env, calls


@pytest.mark.parametrize("deploy_fails", [False, True])
def test_apply_restores_lead_access_after_board_setup(
    tmp_path, monkeypatch, deploy_fails
):
    apply, _private, lead_env, calls = board_apply_sandbox(tmp_path, monkeypatch)

    if deploy_fails:
        monkeypatch.setattr(
            board, "deploy", Mock(side_effect=RuntimeError("deploy failed"))
        )
        with pytest.raises(RuntimeError, match="deploy failed"):
            apply(True)
    else:
        apply(True)

    assert calls == ["play", "http://127.0.0.1:33689"]
    assert lead_env == {"CAMPO_FORGEJO_TOKEN": "restored"}


def test_apply_leaves_lead_access_alone_when_removing_the_board(tmp_path, monkeypatch):
    apply, private, lead_env, calls = board_apply_sandbox(tmp_path, monkeypatch)
    (private / board.ENABLED).touch()

    apply(False)

    assert calls == ["disable"]
    assert lead_env == {"CAMPO_FORGEJO_TOKEN": "before-apply"}
