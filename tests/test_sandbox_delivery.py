"""The delivery timer: the sandbox YAML block, the unit pair and the removal."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from control_plane.sandbox import delivery, delivery_pause, install, settings

REVISION = "a" * 40
AGENT = "11111111-2222-4333-8444-555555555555"
LEAD = "99999999-8888-4777-8666-555555555555"
SERVICE = "campo-delivery-reconcile.service"
TIMER = "campo-delivery-reconcile.timer"


def load(tmp_path, text):
    path = tmp_path / "sandbox.yml"
    path.write_text(f"revision: {REVISION}\n{text}")
    return settings.load(path, default_revision=lambda: REVISION)


ROUTING = (
    "models:\n"
    "  local: {name: local-model, port: 18818}\n"
    "default_model: local\n"
    "agent_models: {lead: local}\n"
    "routing:\n"
    "  enabled: true\n"
    "  pools:\n"
    "    qa:\n"
    "      models: [local]\n"
)


def test_a_reviewer_pool_needs_an_enabled_routing_pool_of_that_name(tmp_path):
    block = "delivery:\n  reviewer_pool: qa\n"
    with pytest.raises(ValueError, match=r"routing\.enabled"):
        load(tmp_path, block)
    with pytest.raises(ValueError, match="not a routing pool"):
        load(tmp_path, ROUTING.replace("    qa:", "    other:") + block)
    with pytest.raises(ValueError, match="reviewer_pool is required"):
        load(tmp_path, ROUTING + "delivery:\n  lead: " + LEAD + "\n")
    with pytest.raises(ValueError, match="unknown"):
        load(tmp_path, ROUTING + f"delivery:\n  pool: [{AGENT}]\n")


def test_the_delivery_block_round_trips_through_applied(tmp_path):
    token = tmp_path / "forgejo.token"
    token.write_text("read-only\n")
    conf = load(
        tmp_path,
        ROUTING + "delivery:\n"
        "  reviewer_pool: qa\n"
        f"  lead: {LEAD}\n"
        "  sla_hours: 6\n"
        "  token_file: forgejo.token\n",
    )
    assert conf["delivery"] == {
        "reviewer_pool": "qa",
        "lead": LEAD,
        "sla_hours": 6.0,
        "enabled": True,
        "autonomous_merge": False,
        "token_file": str(token.absolute()),
    }
    state = {
        "revision": REVISION,
        "vm": settings.DEFAULT_VM,
        "delivery": conf["delivery"],
    }
    assert settings.applied(state)["delivery"] == conf["delivery"]
    assert "delivery" not in settings.applied(
        {key: value for key, value in state.items() if key != "delivery"}
    )


def test_a_sandbox_without_the_key_keeps_the_reconciler_unconfigured(tmp_path):
    assert "delivery" not in load(tmp_path, "")
    assert delivery.parse(None) == {}


@pytest.mark.parametrize(
    "block",
    [
        {"reviewer": AGENT},
        {"reviewer_pool": "Not A Pool"},
        {"sla_hours": -1},
        {"sla_hours": "soon"},
        {"enabled": "yes"},
        {"pool": [AGENT]},
        {"git_url": "http://forgejo:3000/with space"},
        {"unknown": 1},
    ],
)
def test_the_delivery_block_refuses_what_it_cannot_run(block, tmp_path):
    with pytest.raises(ValueError, match="delivery"):
        load(
            tmp_path,
            "delivery:\n" + f"  {next(iter(block))}: {block[next(iter(block))]!r}\n",
        )


def fake_run(monkeypatch, calls):
    """A guest whose `sudo tee` really writes, and whose systemctl only records."""

    def run(*argv, capture=False, data=None):
        calls.append(list(argv))
        if argv[:2] == ("sudo", "tee"):
            Path(argv[2]).write_text(data)
        if argv[:2] == ("sudo", "rm"):
            Path(argv[-1]).unlink(missing_ok=True)
        return ""

    monkeypatch.setattr(vars(delivery)["install"], "run", run)


def options(tmp_path):
    return delivery.Options(
        place=delivery.Place(
            git_url="http://forgejo:3000",
            repository="campo-team/campo",
            company="01fe2b7e-fca6-4c2d-849c-baae4110d27d",
            project="38d1a613-194b-4871-a231-c90858097457",
        ),
        reviewer_pool="qa",
        lead=LEAD,
        sla_hours=6.0,
        environment=tmp_path / "delivery.env",
    )


def test_the_timer_is_armed_with_a_oneshot_and_left_alone_when_unchanged(
    tmp_path, monkeypatch
):
    calls: list[list[str]] = []
    fake_run(monkeypatch, calls)
    delivery.enable(tmp_path, options(tmp_path))
    service = (tmp_path / SERVICE).read_text()
    assert "Type=oneshot" in service
    assert f"EnvironmentFile={tmp_path / 'delivery.env'}" in service
    assert "ExecStart=/usr/bin/python3 -m control_plane.delivery.reconcile" in service
    assert "--git-url http://" in service
    assert "--repository campo-team/campo" in service
    assert "--company-id 01fe2b7e-fca6-4c2d-849c-baae4110d27d" in service
    assert "--project-id 38d1a613-194b-4871-a231-c90858097457" in service
    assert "--reviewer-pool qa" in service
    assert f"--lead {LEAD}" in service
    assert "--pool " not in service
    assert "--sla-hours 6" in service
    timer = (tmp_path / TIMER).read_text()
    assert "OnUnitActiveSec=2min" in timer
    assert "RandomizedDelaySec=20s" in timer
    # With these two, a timer started long after the boot never runs. See TimerSpec.
    assert "OnActiveSec=2min" in timer
    assert "OnBootSec" not in timer
    assert "Persistent" not in timer
    assert f"Unit={SERVICE}" in timer
    assert ["sudo", "systemctl", "daemon-reload"] in calls
    assert ["sudo", "systemctl", "enable", "--now", TIMER] in calls
    before = len(calls)
    delivery.enable(tmp_path, options(tmp_path))
    assert [call for call in calls[before:] if call[:2] == ["sudo", "tee"]] == []
    assert [call for call in calls[before:] if call[:2] == ["sudo", "systemctl"]] == [
        ["sudo", "systemctl", "enable", "--now", TIMER]
    ]


def test_delivery_mode_uses_the_same_config_as_the_merge_timer(tmp_path):
    from dataclasses import replace

    base = replace(options(tmp_path), sandbox="work", owner_gated="/etc/gated.json")
    assert "--landing export" in base.command()
    assert "--landing merge" in replace(base, autonomous_merge=True).command()
    assert "--sandbox work" in base.command()
    assert "--owner-gated /etc/gated.json" in base.command()
    assert "--landing-sweep-stamp" not in base.command()


def test_disabling_stops_the_timer_and_removes_both_units(tmp_path, monkeypatch):
    calls: list[list[str]] = []
    fake_run(monkeypatch, calls)
    delivery.enable(tmp_path, options(tmp_path))
    delivery.disable(tmp_path)
    assert not (tmp_path / SERVICE).exists()
    assert not (tmp_path / TIMER).exists()
    assert ["sudo", "systemctl", "disable", "--now", TIMER] in calls
    assert calls[-1] == ["sudo", "systemctl", "daemon-reload"]
    # A disabled sandbox that applies again must not find the timer back.
    assert delivery.apply({"enabled": False}, tmp_path, Mock()) == "disabled"
    assert not (tmp_path / TIMER).exists()


def test_apply_waits_instead_of_installing_a_timer_that_cannot_run(
    tmp_path, monkeypatch
):
    calls: list[list[str]] = []
    fake_run(monkeypatch, calls)
    assert (
        delivery.apply(
            {"reviewer_pool": "qa", "token_file": "/nonexistent/forgejo.token"},
            tmp_path,
            directory=tmp_path,
        )
        == "waiting for a repository, a project and a read-only token"
    )
    # Neither unit exists on a fresh sandbox, so systemctl disable is not called.
    assert calls == []


def test_disable_is_a_noop_when_units_are_absent(tmp_path, monkeypatch):
    calls: list[list[str]] = []
    fake_run(monkeypatch, calls)
    assert delivery.apply(None, tmp_path, directory=tmp_path) == "disabled"
    assert calls == []


def test_parse_requires_reviewer_when_enabled():
    with pytest.raises(ValueError, match=r"delivery\.reviewer"):
        delivery.parse({"enabled": True})
    assert delivery.parse({"enabled": False}) == {"enabled": False}


def delivery_ready(tmp_path):
    """A sandbox with an admitted repository, a read-only token and an owner login."""
    team_dir = tmp_path / "team"
    team_dir.mkdir()
    (team_dir / "hermes-profile-policy.json").write_text(
        '{"companyId": "c1", "projectId": "p1", "paperclipApiUrl": "http://127.0.0.1:3100"}'
    )
    (team_dir / "forgejo-agent-access.json").write_text(
        '{"companies": {"c1": {"p1": {"owner": "campo-team", "repo": "campo"}}}}'
    )
    token_file = tmp_path / "forgejo.token"
    token_file.write_text("ro-secret\n")
    (tmp_path / "paperclip-password").write_text("owner-secret\n")
    return token_file


class FakeDeliveryApi:
    """The two Paperclip calls `credentials` makes, and the project it reads."""

    def __init__(self, scopes):
        self.scopes = scopes

    def call(self, path, payload=None, method=None):
        if path == "/api/companies/c1/agents":
            if payload is None:
                return []
            return {"id": "agent-delivery", "name": payload["name"]}
        if path == "/api/agents/agent-delivery/keys":
            if payload is None:
                return []
            scope = payload["scope"]
            # Mirror Paperclip's real POST /api/agents/:id/keys validation union.
            assert scope.get("kind") in {"standard", "task_bridge", "skill_test"}
            self.scopes.append(scope)
            return {"id": "key-1", "token": "pc-secret"}
        raise AssertionError(f"Unexpected call: {method or 'GET'} {path}")

    def object(self, path):
        if path == "/api/projects/p1":
            return {"leadAgentId": "agent-lead"}
        raise AssertionError(f"Unexpected object: {path}")


DELIVERY_ROUTING = {
    "enabled": True,
    "pools": {"qa": {"models": ["claude-sonnet-medium"]}},
}


def test_credentials_provisions_standard_paperclip_key_scope(tmp_path):
    token_file = delivery_ready(tmp_path)
    scopes: list[dict[str, object]] = []
    opts = delivery.credentials(
        tmp_path,
        {"reviewer_pool": "qa", "token_file": str(token_file)},
        FakeDeliveryApi(scopes),
        routing=DELIVERY_ROUTING,
    )
    assert opts is not None
    assert opts.place.repository == "campo-team/campo"
    assert opts.lead == "agent-lead"
    assert scopes == [{"kind": "standard"}]
    env_text = (tmp_path / "delivery" / "delivery.env").read_text()
    assert "PAPERCLIP_API_KEY=pc-secret" in env_text
    assert "CAMPO_GIT_TOKEN=ro-secret" in env_text
    assert "PAPERCLIP_OWNER_EMAIL=owner@example.test" in env_text
    assert "PAPERCLIP_OWNER_PASSWORD=owner-secret" in env_text


def test_credentials_stages_the_owner_gated_list(tmp_path):
    """The merge service reads the project's globs from a root-only file."""
    token_file = delivery_ready(tmp_path)
    opts = delivery.credentials(
        tmp_path,
        {
            "reviewer_pool": "qa",
            "token_file": str(token_file),
            "owner_gated": [".forgejo/**", "requirements.lock"],
        },
        FakeDeliveryApi([]),
        routing=DELIVERY_ROUTING,
    )
    assert opts is not None
    staged = Path(opts.owner_gated)
    assert staged.read_text() == '[\n  ".forgejo/**",\n  "requirements.lock"\n]\n'
    assert staged.stat().st_mode & 0o777 == 0o600
    assert f"--owner-gated {staged}" in opts.merge_command()


def test_autonomous_merge_needs_actions_on_the_admitted_repository(tmp_path):
    token_file = delivery_ready(tmp_path)
    block = {
        "reviewer_pool": "qa",
        "token_file": str(token_file),
        "autonomous_merge": True,
    }
    with pytest.raises(ValueError, match="Actions"):
        delivery.credentials(
            tmp_path,
            block,
            FakeDeliveryApi([]),
            routing=DELIVERY_ROUTING,
        )
    (tmp_path / "actions-policy.json").write_text(
        '{"repositories": ["campo"], "runner": {"cpus": 2, "memory_gib": 4}}'
    )
    opts = delivery.credentials(
        tmp_path,
        block,
        FakeDeliveryApi([]),
        routing=DELIVERY_ROUTING,
    )
    assert opts is not None
    assert opts.merge_command().startswith("/usr/bin/python3 -m control_plane.")


def test_owner_gated_keeps_the_workflow_always_gated():
    conf = delivery.parse({"enabled": False, "owner_gated": ["requirements.lock"]})
    assert conf["owner_gated"] == [".forgejo/**", "requirements.lock"]
    assert "owner_gated" not in delivery.parse({"enabled": False})
    with pytest.raises(ValueError, match="non-empty list"):
        delivery.parse({"enabled": False, "owner_gated": []})
    with pytest.raises(ValueError, match="can't start with"):
        delivery.parse({"enabled": False, "owner_gated": [".forgejo/**", "!x"]})


def test_paperclip_from_env_prefers_owner_session_and_falls_back_to_bearer(
    monkeypatch,
):
    from control_plane.clients import paperclip

    seen: list[tuple[str, str, object, object]] = []

    def fake_owner(origin, email, password, *, public_origin=None, timeout=15):
        del public_origin, timeout
        seen.append(("owner", origin, email, password))
        return lambda path, body=None, method=None: {"mode": "owner"}

    class FakeClient:
        def __init__(self, origin, token, *, headers=None, timeout=15):
            del timeout
            seen.append(
                ("bearer", origin, token, (headers or {}).get("X-Paperclip-Run-Id"))
            )

        def call(self, path, body=None, method=None):
            return {"mode": "bearer"}

    monkeypatch.setattr(paperclip, "paperclip_owner", fake_owner)
    monkeypatch.setattr(paperclip, "PaperclipClient", FakeClient)
    monkeypatch.setenv("PAPERCLIP_API_URL", "http://127.0.0.1:3100")
    monkeypatch.setenv("PAPERCLIP_API_KEY", "pc-key")
    monkeypatch.setenv("PAPERCLIP_RUN_ID", "run-123")
    monkeypatch.setenv("PAPERCLIP_OWNER_EMAIL", "owner@example.test")
    monkeypatch.setenv("PAPERCLIP_OWNER_PASSWORD", "owner-pw")

    assert paperclip.paperclip_from_env()("/api/health") == {"mode": "owner"}
    assert seen[-1] == (
        "owner",
        "http://127.0.0.1:3100",
        "owner@example.test",
        "owner-pw",
    )

    monkeypatch.delenv("PAPERCLIP_OWNER_EMAIL")
    monkeypatch.delenv("PAPERCLIP_OWNER_PASSWORD")
    assert paperclip.paperclip_from_env()("/api/health") == {"mode": "bearer"}
    assert seen[-1] == ("bearer", "http://127.0.0.1:3100", "pc-key", "run-123")


def test_review_policy_emits_only_paperclip_accepted_stage_types():
    from control_plane.delivery import policy as rw_policy

    payload = rw_policy.review_policy("reviewer-id", "author-id")
    assert payload["reviewPolicy"] == "not_creator"
    stages = payload["executionPolicy"]["stages"]
    assert stages == [
        {
            "type": "review",
            "participants": [{"type": "agent", "agentId": "reviewer-id"}],
        }
    ]
    assert all(stage["type"] in {"review", "approval"} for stage in stages)


@pytest.mark.parametrize(
    ("mode", "restarted_on_error"),
    [("upgrade", False), ("vault", False), ("model", True)],
)
def test_an_apply_keeps_the_timers_stopped(
    tmp_path, monkeypatch, mode, restarted_on_error
):
    calls = []
    monkeypatch.setattr(install, "run", lambda *args: calls.append(args))
    with delivery_pause.paused(mode, tmp_path):
        pass
    assert calls == []  # A sandbox without timers has nothing to stop.

    timers = (TIMER, "campo-delivery-merge.timer")
    for name in timers:
        (tmp_path / name).touch()
    stop = ("sudo", "systemctl", "stop", *timers)
    start = ("sudo", "systemctl", "start", *timers)
    with delivery_pause.paused(mode, tmp_path):
        assert calls == [stop]
    # Normal exit restarts still-present units so unchanged timers stay active.
    assert calls == [stop, start]

    calls.clear()
    with pytest.raises(RuntimeError), delivery_pause.paused(mode, tmp_path):
        raise RuntimeError
    # A failed update restores a snapshot, and that waits for idle agents.
    assert calls == ([stop, start] if restarted_on_error else [stop])
