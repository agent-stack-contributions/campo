"""Routing pools come from the YAML, and the pool labels are created once."""

import json
from typing import Any

import pytest

from control_plane.routing import config
from control_plane.sandbox import models, settings

REVISION = "b" * 40

CATALOG = {
    "local": {"name": "local-model", "port": 18818},
    "gateway": {"name": "deepseek", "port": 19439, "api_key_file": "gateway.key"},
    "second": {"name": "second-model", "port": 19439, "api_key_file": "gateway.key"},
    "shared": {
        "name": "shared-model",
        "port": 19440,
        "api_key_file": "gateway.key",
        "quota_group": "team-share",
    },
}

BLOCK = {
    "enabled": True,
    "pools": {
        "engineer": {
            "models": ["local", "gateway"],
            "default_tier": "senior",
            "max_open": {"junior": 2},
        },
        "qa": {"models": ["second"]},
        "review": {"models": ["shared"]},
    },
    "cooldown": {"default_minutes": 45},
    "escalate_after_hours": 6,
}


def parsed(tmp_path, value=BLOCK, catalog=CATALOG, identities=frozenset({"lead"})):
    return config.parse(value, catalog, set(identities), tmp_path)


def test_pools_parse_with_their_defaults(tmp_path):
    result = parsed(tmp_path)
    assert result["enabled"] is True
    assert result["pools"]["engineer"] == {
        "models": ["local", "gateway"],
        "standby": "",
        "default_tier": "senior",
        "max_open": {"junior": 2, "standard": 3, "senior": 3},
    }
    assert result["pools"]["qa"]["default_tier"] == "standard"
    assert result["pools"]["qa"]["max_open"] == {
        "junior": 1,
        "standard": 3,
        "senior": 3,
    }
    assert result["cooldown"] == {"default_minutes": 45, "max_hours": 168}
    assert result["escalate_after_hours"] == 6


def test_the_labels_name_each_pool_and_tier_once(tmp_path):
    assert parsed(tmp_path)["labels"] == [
        "pool:engineer",
        "pool:qa",
        "pool:review",
        "tier:junior",
        "tier:senior",
        "tier:standard",
    ]


def test_disabled_routing_creates_no_labels(tmp_path):
    result = parsed(tmp_path, {"enabled": False, "pools": BLOCK["pools"]})
    assert result["enabled"] is False
    assert result["labels"] == []
    assert sorted(result["pools"]) == ["engineer", "qa", "review"]


def test_a_pooled_model_cannot_fall_back(tmp_path):
    catalog = {"local": {"name": "local-model", "port": 18818, "fallback": "gateway"}}
    with pytest.raises(ValueError, match="the pool is the fallback"):
        parsed(
            tmp_path, {"enabled": True, "pools": {"qa": {"models": ["local"]}}}, catalog
        )


def test_a_model_outside_every_pool_may_still_fall_back(tmp_path):
    catalog = {
        "local": {"name": "local-model", "port": 18818},
        "gateway": {
            "name": "deepseek",
            "port": 19439,
            "fallback": "local",
        },
    }
    result = parsed(
        tmp_path, {"enabled": True, "pools": {"qa": {"models": ["local"]}}}, catalog
    )
    assert result["pools"]["qa"]["models"] == ["local"]


def test_a_disabled_block_may_still_fall_back(tmp_path):
    catalog = {
        "local": {"name": "local-model", "port": 18818, "fallback": "gateway"},
        "gateway": {"name": "deepseek", "port": 19439},
    }
    result = parsed(
        tmp_path, {"enabled": False, "pools": {"qa": {"models": ["local"]}}}, catalog
    )
    assert result["enabled"] is False
    assert result["pools"]["qa"]["models"] == ["local"]
    assert result["labels"] == []


def test_a_pool_may_not_take_an_identity(tmp_path):
    with pytest.raises(ValueError, match="is also an assignment"):
        parsed(tmp_path, identities=frozenset({"lead", "review"}))


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ({"enabled": "yes"}, "routing.enabled must be true or false"),
        (
            {"enabled": True, "pools": {"qa": {"models": ["local"]}}, "tiers": []},
            "Invalid routing mapping",
        ),
        (
            {"enabled": True, "pools": {"QA Lead": {"models": ["local"]}}},
            "lowercase role slugs",
        ),
        (
            {"enabled": True, "pools": {"qa": {"models": []}}},
            "needs a list of distinct models",
        ),
        (
            {"enabled": True, "pools": {"qa": {"models": ["local", "local"]}}},
            "needs a list of distinct models",
        ),
        (
            {"enabled": True, "pools": {"qa": {"models": ["missing"]}}},
            "which is not in models",
        ),
        (
            {"enabled": True, "pools": {"qa": {"models": ["local"], "tier": "senior"}}},
            "Invalid routing pool qa mapping",
        ),
        (
            {
                "enabled": True,
                "pools": {"qa": {"models": ["local"], "default_tier": "staff"}},
            },
            "default_tier must be one of",
        ),
        (
            {
                "enabled": True,
                "pools": {"qa": {"models": ["local"], "max_open": {"staff": 1}}},
            },
            "Invalid routing pool qa max_open mapping",
        ),
        (
            {
                "enabled": True,
                "pools": {"qa": {"models": ["local"], "max_open": {"junior": -1}}},
            },
            "routing pool qa max_open junior",
        ),
        (
            {"enabled": True, "pools": {}},
            "routing.enabled needs at least one pool",
        ),
        (
            {
                "enabled": True,
                "pools": {"qa": {"models": ["local"]}},
                "cooldown": {"default_minutes": 0},
            },
            "routing.cooldown.default_minutes",
        ),
        (
            {
                "enabled": True,
                "pools": {"qa": {"models": ["local"]}},
                "cooldown": {"default_minutes": 90, "max_hours": 1},
            },
            "at most max_hours in minutes",
        ),
        (
            {
                "enabled": True,
                "pools": {"qa": {"models": ["local"]}},
                "escalate_after_hours": 0,
            },
            "routing.escalate_after_hours",
        ),
        (
            {
                "enabled": True,
                "pools": {"qa": {"models": ["local"]}},
                "escalate_after_hours": 999,
            },
            "routing.escalate_after_hours",
        ),
    ],
)
def test_invalid_routing_blocks_are_refused(tmp_path, value, message):
    with pytest.raises(ValueError, match=message):
        parsed(tmp_path, value)


def test_a_sandbox_without_a_routing_block_has_none(tmp_path):
    assert config.parse(None, CATALOG, {"lead"}, tmp_path) is None


def test_half_a_pool_name_is_too_long(tmp_path):
    long_name = "e" * 44
    with pytest.raises(ValueError, match="at most 43 characters"):
        parsed(tmp_path, {"enabled": True, "pools": {long_name: {"models": ["local"]}}})


def test_models_that_share_a_credential_share_a_quota_group(tmp_path):
    (tmp_path / "gateway.key").write_text("fixture\n")
    groups = parsed(tmp_path)["groups"]
    assert groups["gateway"] == groups["second"]
    assert groups["gateway"] != groups["local"]
    assert len(groups) == 4


def test_a_declared_quota_group_wins(tmp_path):
    (tmp_path / "gateway.key").write_text("fixture\n")
    assert parsed(tmp_path)["groups"]["shared"] == "team-share"


def test_a_model_may_declare_its_quota_group(tmp_path):
    (tmp_path / "gateway.key").write_text("fixture\n")
    route = models.resolve_model(
        {
            "name": "deepseek",
            "port": 19439,
            "api_key_file": "gateway.key",
            "quota_group": "team-share",
        },
        tmp_path,
        {},
    )
    assert models.quota_group(route) == "team-share"
    assert models.quota_group(
        models.resolve_model({"name": "local-model", "port": 18818}, tmp_path, {})
    ).startswith("qg-")
    with pytest.raises(ValueError, match=r"model\.quota_group"):
        models.resolve_model(
            {"name": "deepseek", "port": 19439, "quota_group": "Team Share"},
            tmp_path,
            {},
        )


def test_pools_parse_from_a_sandbox_file(tmp_path):
    (tmp_path / "gateway.key").write_text("fixture\n")
    (tmp_path / "sandbox.yml").write_text(
        "models:\n"
        "  local: {name: local-model, port: 18818}\n"
        "  gateway: {name: deepseek, port: 19439, api_key_file: gateway.key}\n"
        "default_model: local\n"
        "agent_models: {lead: local}\n"
        "routing:\n"
        "  enabled: true\n"
        "  pools:\n"
        "    engineer:\n"
        "      models: [local, gateway]\n"
        "      default_tier: senior\n"
    )
    state = settings.load(tmp_path / "sandbox.yml", default_revision=lambda: REVISION)
    assert state["routing"]["pools"]["engineer"]["default_tier"] == "senior"
    assert "pool:engineer" in state["routing"]["labels"]
    assert (
        settings.applied({"revision": REVISION, **state})["routing"] == state["routing"]
    )


def test_a_sandbox_without_routing_state_reads_back_unchanged(tmp_path):
    (tmp_path / "sandbox.yml").write_text(
        "models:\n  local: {name: local-model, port: 18818}\n"
        "default_model: local\n"
        "agent_models: {lead: local}\n"
    )
    state = settings.load(tmp_path / "sandbox.yml", default_revision=lambda: REVISION)
    assert "routing" not in state
    assert "routing" not in settings.applied({"revision": REVISION, **state})


class FakeApi:
    def __init__(self, existing: list[str] | None = None) -> None:
        self.existing = list(existing or [])
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    def call(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        method: str | None = None,
        form: bool = False,
    ) -> Any:
        self.calls.append((path, body))
        if body is None:
            return [{"name": name} for name in self.existing]
        self.existing.append(body["name"])
        return dict(body)


def test_labels_are_created_once(tmp_path):
    names = parsed(tmp_path)["labels"]
    api = FakeApi(["pool:qa", "tier:standard"])
    created = config.ensure(api, "company-1", names)
    assert created == ["pool:engineer", "pool:review", "tier:junior", "tier:senior"]
    assert api.calls == [
        ("/api/companies/company-1/labels", None),
        (
            "/api/companies/company-1/labels",
            {"name": "pool:engineer", "color": config.POOL_LABEL_COLOR},
        ),
        (
            "/api/companies/company-1/labels",
            {"name": "pool:review", "color": config.POOL_LABEL_COLOR},
        ),
        (
            "/api/companies/company-1/labels",
            {"name": "tier:junior", "color": config.TIER_LABEL_COLOR},
        ),
        (
            "/api/companies/company-1/labels",
            {"name": "tier:senior", "color": config.TIER_LABEL_COLOR},
        ),
    ]
    assert config.ensure(api, "company-1", names) == []
    assert len(api.calls) == 6


def test_apply_creates_the_labels_once_and_only_when_routing_is_on(tmp_path):
    names = parsed(tmp_path)["labels"]
    api = FakeApi()
    assert config.apply(api, "company-1", {"enabled": True, "labels": names}) == names
    assert config.apply(api, "company-1", {"enabled": True, "labels": names}) == []
    assert config.apply(api, "company-1", {"enabled": False, "labels": names}) == []
    assert config.apply(api, "company-1", None) == []
    assert len(api.calls) == len(names) + 2


def test_apply_creates_the_pool_labels(tmp_path, monkeypatch):
    from control_plane.sandbox import delivery, install, team

    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    (tmp_path / "team").mkdir()
    (tmp_path / "team" / team.POLICY).write_text(json.dumps({"companyId": "company-1"}))
    api = FakeApi(["pool:qa"])
    monkeypatch.setattr(delivery, "owner", lambda private: api)

    delivery.route_pools(tmp_path, parsed(tmp_path))

    assert api.calls[0] == ("/api/companies/company-1/labels", None)
    assert [body["name"] for _, body in api.calls if body] == [
        "pool:engineer",
        "pool:review",
        "tier:junior",
        "tier:senior",
        "tier:standard",
    ]


def test_apply_creates_nothing_before_the_team_is_set_up(tmp_path, monkeypatch):
    from control_plane.sandbox import delivery, install

    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    api = FakeApi()
    monkeypatch.setattr(delivery, "owner", lambda private: api)

    delivery.route_pools(tmp_path, parsed(tmp_path))

    assert api.calls == []


def test_only_a_keyless_route_is_probed_as_a_local_endpoint(tmp_path):
    (tmp_path / "gateway.key").write_text("fixture\n")
    local = parsed(tmp_path)["local"]
    assert set(local) == {"local"}
    assert local["local"].endswith(":18818/v1")


def test_a_pool_parses_an_optional_standby_model(tmp_path):
    block = {
        "enabled": True,
        "pools": {
            "engineer": {"models": ["local"], "standby": "gateway"},
        },
    }
    result = parsed(tmp_path, block)
    assert result["pools"]["engineer"]["standby"] == "gateway"


def test_a_standby_must_be_a_catalog_model(tmp_path):
    block = {
        "enabled": True,
        "pools": {"engineer": {"models": ["local"], "standby": "nope"}},
    }
    with pytest.raises(ValueError, match="standby must name a model"):
        parsed(tmp_path, block)


def test_a_standby_cannot_duplicate_a_primary_model(tmp_path):
    block = {
        "enabled": True,
        "pools": {"engineer": {"models": ["local"], "standby": "local"}},
    }
    with pytest.raises(ValueError, match="already a primary model"):
        parsed(tmp_path, block)


def test_parse_resets_at_normalizes_milliseconds_and_rejects_bad_lengths():
    from datetime import UTC, datetime

    from control_plane.routing import availability as av

    # 13-digit Unix milliseconds normalize cleanly to the exact second.
    ms_text = '{"type":"usage_limit_reached","resets_at":1797653303000}'
    assert av.parse_resets_at(ms_text) == datetime.fromtimestamp(1797653303, tz=UTC)
    # 11-, 12-, and 14-digit values are rejected rather than pausing forever.
    for bad in ("17976533030", "179765330300", "17976533030000"):
        assert (
            av.parse_resets_at(f'{{"type":"usage_limit_reached","resets_at":{bad}}}')
            is None
        )


def test_failed_pause_or_resume_does_not_mutate_metadata():
    from datetime import UTC, datetime

    from control_plane.routing import availability as av

    calls: list[tuple[str, str]] = []

    def failing_api(path: str, _body: object = None, method: str = "GET") -> None:
        calls.append((method, path))
        if path.endswith(("/pause", "/resume")):
            raise RuntimeError("transient 503")

    now = datetime(2026, 12, 16, 0, 0, tzinfo=UTC)
    agents = [
        {
            "id": "a-err",
            "status": "error",
            "errorReason": '{"type":"usage_limit_reached","resets_at":1797653303}',
            "metadata": {},
        },
        {
            "id": "a-paused",
            "status": "paused",
            "metadata": {
                av.PAUSE_REASON: av.QUOTA,
                av.RESUMES_AT: "2026-12-15T00:00:00Z",
            },
        },
    ]
    result = av.reconcile_pauses(failing_api, agents, now)
    assert result["a-err"].startswith("failed:")
    assert result["a-paused"].startswith("failed:")
    # Neither agent received a PATCH before its pause/resume POST succeeded.
    assert all(method != "PATCH" for method, _ in calls)


def test_pause_rolls_back_via_resume_when_metadata_patch_fails():
    from datetime import UTC, datetime

    from control_plane.routing import availability as av

    calls: list[tuple[str, str]] = []

    def patch_fails(path: str, _body: object = None, method: str = "GET") -> None:
        calls.append((method, path))
        if method == "PATCH":
            raise RuntimeError("patch failed")

    now = datetime(2026, 12, 16, 0, 0, tzinfo=UTC)
    agent = {
        "id": "a-err",
        "status": "error",
        "errorReason": '{"type":"usage_limit_reached","resets_at":1797653303}',
        "metadata": {},
    }
    result = av.reconcile_pauses(patch_fails, [agent], now)
    assert result["a-err"].startswith("failed:")
    assert calls == [
        ("POST", "/api/agents/a-err/pause"),
        ("PATCH", "/api/agents/a-err"),
        ("POST", "/api/agents/a-err/resume"),
    ]
