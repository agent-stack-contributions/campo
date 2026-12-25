"""Unit tests for automated Paperclip Zulip stream enabling and activation."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from control_plane.clients.http import ClientError
from control_plane.host import zulip_activation, zulip_paperclip
from control_plane.host.config import load


def test_sync_endpoint_resources_enables_only_when_none_enabled() -> None:
    calls: list[tuple[str | None, str, Any]] = []
    resources: list[dict[str, Any]] = [
        {"id": "res-1", "availability": "available", "enabled": False},
        {"id": "res-2", "availability": "available", "enabled": False},
        {"id": "res-3", "availability": "unavailable", "enabled": False},
    ]

    def fake_call(path: str, body: Any = None, method: str | None = None) -> Any:
        calls.append((method, path, body))
        if method is None:
            return list(resources)
        if method == "PUT":
            assert path == "/api/chat-endpoints/ep-1/resources"
            assert body == {
                "resources": [
                    {"id": "res-1", "enabled": True},
                    {"id": "res-2", "enabled": True},
                    {"id": "res-3", "enabled": False},
                ]
            }
            for entry in resources:
                match = next(r for r in body["resources"] if r["id"] == entry["id"])
                entry["enabled"] = match["enabled"]
            return list(resources)
        raise AssertionError(f"Unexpected call: {method} {path}")

    assert zulip_activation.sync_endpoint_resources(fake_call, "ep-1") is True
    calls.clear()
    # Once any stream is enabled, re-sync must not override operator disables.
    resources[1]["enabled"] = False
    assert zulip_activation.sync_endpoint_resources(fake_call, "ep-1") is False
    assert [m for m, _, _ in calls] == [None]


def test_link_operator_principal_prefers_principal_id_and_extracts_url_token() -> None:
    calls: list[tuple[str | None, str, Any]] = []
    state: dict[str, Any] = {"status": "pending", "paperclipUserId": None}

    def fake_call(path: str, body: Any = None, method: str | None = None) -> Any:
        calls.append((method, path, body))
        if path == "/api/chat-endpoints/ep-1/principals":
            return [
                {
                    "id": "link-row-uuid",
                    "principalId": "stable-principal-uuid",
                    "externalDetail": "@Owner@Example.com",
                    "status": state["status"],
                    "paperclipUserId": state["paperclipUserId"],
                }
            ]
        if (
            path
            == "/api/chat-endpoints/ep-1/principals/stable-principal-uuid/link-intent"
        ):
            return {
                "confirmationUrl": "https://paperclip.example.com/chat-identity/confirm?token=tok-abc-123"
            }
        if path == "/api/chat-identity-links/confirm":
            assert body == {"token": "tok-abc-123"}
            state["status"] = "linked"
            state["paperclipUserId"] = "user-1"
            return {"status": "linked"}
        raise AssertionError(f"Unexpected call: {method} {path}")

    assert (
        zulip_activation.link_operator_principal(fake_call, "ep-1", "owner@example.com")
        is True
    )
    assert (
        zulip_activation.link_operator_principal(fake_call, "ep-1", "owner@example.com")
        is False
    )


@pytest.mark.parametrize(
    "principals",
    [
        [
            {
                "id": "p1",
                "externalDetail": "@owner@example.com",
                "status": "pending",
                "isBot": True,
            }
        ],
        [
            {
                "id": "p1",
                "externalDetail": "@owner@example.com",
                "status": "pending",
                "kind": "bot",
            }
        ],
        [
            {
                "id": "p1",
                "externalDetail": "owner@example.com",
                "status": "pending",
            }
        ],
        [
            {
                "id": "p1",
                "externalDetail": "@not-an-email",
                "status": "pending",
            }
        ],
        [
            {
                "id": "p1",
                "externalDetail": "@owner@example.com",
                "status": "revoked",
            }
        ],
        [
            {
                "id": "p1",
                "externalDetail": "@owner@example.com",
                "status": "pending",
            },
            {
                "id": "p2",
                "externalDetail": "@owner@example.com",
                "status": "pending",
            },
        ],
    ],
)
def test_link_operator_principal_rejects_bots_bad_formats_and_ambiguity(
    principals: list[dict[str, Any]],
) -> None:
    def fake_call(path: str, body: Any = None, method: str | None = None) -> Any:
        if path == "/api/chat-endpoints/ep-1/principals":
            return principals
        raise AssertionError(f"Should not issue link request: {method} {path}")

    assert (
        zulip_activation.link_operator_principal(fake_call, "ep-1", "owner@example.com")
        is False
    )


def test_try_activate_prefers_finish_when_supported() -> None:
    calls: list[str] = []

    def fake_call(path: str, body: Any = None, method: str | None = None) -> Any:
        calls.append(path)
        if path.endswith("/principals"):
            return []
        if path.endswith("/finish"):
            return {"status": "active"}
        raise AssertionError(f"Unexpected call: {method} {path}")

    status, linked = zulip_activation.try_activate_verifying_endpoint(
        fake_call, "ep-1", operator_email="owner@example.com"
    )
    assert status == "active"
    assert linked is False
    assert calls == [
        "/api/chat-endpoints/ep-1/principals",
        "/api/chat-endpoints/ep-1/finish",
    ]


def test_try_activate_falls_back_to_test_and_tolerates_incomplete_round_trip() -> None:
    received: dict[str, str | None] = {"at": None}
    test_status: dict[str, Any] = {"status": "active"}

    def fake_call(path: str, body: Any = None, method: str | None = None) -> Any:
        if path.endswith("/principals"):
            return []
        if path.endswith("/finish"):
            raise ClientError("POST", path, 409)
        if path.endswith("/test-status"):
            return {"messageReceivedAt": received["at"]}
        if path.endswith("/test"):
            if test_status.get("conflict"):
                raise ClientError("POST", path, 409)
            return test_status
        raise AssertionError(f"Unexpected call: {method} {path}")

    assert zulip_activation.try_activate_verifying_endpoint(
        fake_call, "ep-1", operator_email="owner@example.com"
    ) == (None, False)

    received["at"] = "2026-12-25T16:30:00Z"
    test_status["conflict"] = True
    assert zulip_activation.try_activate_verifying_endpoint(
        fake_call, "ep-1", operator_email="owner@example.com"
    ) == (None, False)

    test_status["conflict"] = False
    assert zulip_activation.try_activate_verifying_endpoint(
        fake_call, "ep-1", operator_email="owner@example.com"
    ) == ("active", False)


def test_try_activate_propagates_forbidden_and_unexpected_server_error() -> None:
    for status in (403, 500):

        def fake_call(
            path: str, body: Any = None, method: str | None = None, code: int = status
        ) -> Any:
            if path.endswith("/finish"):
                raise ClientError("POST", path, code)
            raise AssertionError(f"Unexpected call: {method} {path}")

        with pytest.raises(ClientError):
            zulip_activation.try_activate_verifying_endpoint(
                fake_call, "ep-1", operator_email=None
            )


def test_activate_zulip_endpoints_links_active_without_touching_resources() -> None:
    synced: list[dict[str, Any]] = [
        {
            "profile": "lead",
            "endpoint_id": "ep-1",
            "status": "verifying",
            "action": "created+configure",
        },
        {
            "profile": "eng",
            "endpoint_id": "ep-2",
            "status": "active",
            "action": "unchanged",
        },
        {
            "profile": "broken",
            "endpoint_id": "ep-3",
            "status": "attention",
            "action": "unchanged",
        },
    ]
    calls: list[str] = []

    def fake_call(path: str, body: Any = None, method: str | None = None) -> Any:
        calls.append(f"{method or 'GET'} {path}")
        if path == "/api/chat-endpoints/ep-1/resources" and method is None:
            return [{"id": "r1", "availability": "available", "enabled": False}]
        if path == "/api/chat-endpoints/ep-1/resources" and method == "PUT":
            return []
        if path == "/api/chat-endpoints/ep-1/principals":
            return []
        if path == "/api/chat-endpoints/ep-1/finish":
            return {"status": "active"}
        if path == "/api/chat-endpoints/ep-2/principals":
            return [
                {
                    "id": "link-2",
                    "principalId": "prin-2",
                    "externalDetail": "@owner@example.com",
                    "status": "pending",
                }
            ]
        if path == "/api/chat-endpoints/ep-2/principals/prin-2/link-intent":
            return {"token": "tok-2"}
        if path == "/api/chat-identity-links/confirm":
            assert body == {"token": "tok-2"}
            return {"status": "linked"}
        raise AssertionError(f"Unexpected call: {method} {path}")

    zulip_activation.activate_zulip_endpoints(
        fake_call, synced, operator_email="owner@example.com"
    )
    assert synced[0]["status"] == "active"
    assert synced[0]["action"] == "created+configure+resources+activated"
    assert synced[1]["status"] == "active"
    assert synced[1]["action"] == "unchanged+linked"
    assert synced[2]["status"] == "attention"
    assert not any("/ep-2/resources" in c for c in calls)


def _write_zulip_host_yaml(tmp_path: Path) -> Any:
    zenv = tmp_path / "lead-zulip.env"
    zenv.write_text("ZULIP_API_KEY=bot-key\n", encoding="utf-8")
    zenv.chmod(0o600)
    host_yml = tmp_path / "host.yml"
    host_yml.write_text(
        f"""name: test-host
state_dir: {tmp_path / "state"}

models:
  codex-medium:
    provider: openai-codex
    name: gpt-6.3-astra
    reasoning_effort: medium

default_model: codex-medium

paperclip:
  port: 3100
  public_url: https://paperclip.example.com
  company_id: "co-1"

hermes:
  runtime: host
  profiles:
    - id: lead
      name: Miriam
      role: lead
      port: 8642
      model: codex-medium
      paperclip:
        agent_id: "agent-lead"
        mcp_enabled: false
      zulip:
        email: lead-bot@zulip.example.internal
        env_file: {zenv}

zulip:
  enabled: true
  ingress: paperclip
  url: https://zulip.example.internal
  dm_policy: allowlist
  chatmode: oncall
""",
        encoding="utf-8",
    )
    return load(host_yml)


def _make_sync_fake_call(*, finish_activates: bool) -> Any:
    endpoints: list[dict[str, Any]] = []
    static_responses: dict[tuple[str | None, str], Any] = {
        ("PATCH", "/api/instance/settings/experimental"): {
            "enableChatConnectors": True
        },
        (None, "/api/chat-endpoints/ep-lead/resources"): [
            {"id": "r1", "availability": "available", "enabled": False}
        ],
        ("PUT", "/api/chat-endpoints/ep-lead/resources"): [],
        (None, "/api/chat-endpoints/ep-lead/principals"): [
            {
                "id": "row-1",
                "principalId": "prin-1",
                "externalDetail": "@owner@example.com",
                "status": "pending",
            }
        ],
        (None, "/api/chat-endpoints/ep-lead/principals/prin-1/link-intent"): {
            "token": "tok-owner"
        },
        (None, "/api/chat-endpoints/ep-lead/test-status"): {"messageReceivedAt": None},
    }

    def fake_call(path: str, body: Any = None, method: str | None = None) -> Any:
        key = (method, path)
        if key in static_responses:
            return static_responses[key]
        if path == "/api/companies/co-1/chat-endpoints":
            if body is None:
                return list(endpoints)
            ep = {
                "id": "ep-lead",
                "provider": "zulip",
                "assignedAgentId": "agent-lead",
                "status": "draft",
                "setup": {"step": "provider_setup"},
            }
            endpoints.append(ep)
            return ep
        if path == "/api/chat-endpoints/ep-lead" and method == "PATCH":
            return endpoints[0]
        if path == "/api/chat-endpoints/ep-lead/setup":
            endpoints[0] = {
                "id": "ep-lead",
                "provider": "zulip",
                "assignedAgentId": "agent-lead",
                "status": "verifying",
                "providerAccountId": "https://zulip.example.internal",
                "botUsername": "lead-bot@zulip.example.internal",
                "setup": {"step": "test"},
            }
            return endpoints[0]
        if path == "/api/chat-identity-links/confirm":
            assert body == {"token": "tok-owner"}
            return {"status": "linked"}
        if path == "/api/chat-endpoints/ep-lead/finish":
            if finish_activates:
                return {"status": "active"}
            raise ClientError("POST", path, 409)
        raise AssertionError(f"Unexpected call: {method} {path}")

    return fake_call


@pytest.mark.parametrize(
    ("finish_activates", "expect_prompt"),
    [(True, False), (False, True)],
)
def test_sync_host_zulip_if_configured_wires_activation_and_logs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    finish_activates: bool,
    expect_prompt: bool,
) -> None:
    cfg = _write_zulip_host_yaml(tmp_path)
    fake_call = _make_sync_fake_call(finish_activates=finish_activates)

    with (
        patch.object(
            zulip_paperclip,
            "resolve_owner_credentials",
            return_value=("owner@example.com", "pw"),
        ),
        patch.object(zulip_paperclip, "paperclip_owner", return_value=fake_call),
    ):
        synced = zulip_paperclip.sync_host_zulip_if_configured(cfg)

    out = capsys.readouterr().out
    assert len(synced) == 1
    expected_status = "active" if finish_activates else "verifying"
    expected_action = (
        "created+configure+resources+linked+activated"
        if finish_activates
        else "created+configure+resources+linked"
    )
    assert synced[0]["status"] == expected_status
    assert synced[0]["action"] == expected_action
    assert f"status={expected_status} action={expected_action}" in out
    assert ("send the test conversation" in out) is expect_prompt
