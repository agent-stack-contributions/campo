"""Unit tests for automated Paperclip Zulip stream enabling and activation."""

from __future__ import annotations

from typing import Any

import pytest

from control_plane.clients.http import ClientError
from control_plane.host import zulip_activation


def test_sync_endpoint_resources_enables_available_only_and_is_idempotent() -> None:
    calls: list[tuple[str | None, str, Any]] = []
    resources: list[dict[str, Any]] = [
        {"id": "res-1", "availability": "available", "enabled": True},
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
    assert zulip_activation.sync_endpoint_resources(fake_call, "ep-1") is False
    assert [m for m, _, _ in calls] == [None]


def test_link_operator_principal_prefers_principal_id_and_extracts_url_token() -> None:
    calls: list[tuple[str | None, str, Any]] = []
    state = {"status": "pending", "paperclipUserId": None}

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


def test_try_activate_propagates_unexpected_server_error() -> None:
    def fake_call(path: str, body: Any = None, method: str | None = None) -> Any:
        if path.endswith("/finish"):
            raise ClientError("POST", path, 500)
        raise AssertionError(f"Unexpected call: {method} {path}")

    with pytest.raises(ClientError):
        zulip_activation.try_activate_verifying_endpoint(
            fake_call, "ep-1", operator_email=None
        )


def test_activate_zulip_endpoints_updates_items_in_place() -> None:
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

    def fake_call(path: str, body: Any = None, method: str | None = None) -> Any:
        if path == "/api/chat-endpoints/ep-1/resources" and method is None:
            return [{"id": "r1", "availability": "available", "enabled": False}]
        if path == "/api/chat-endpoints/ep-1/resources" and method == "PUT":
            return []
        if path == "/api/chat-endpoints/ep-2/resources":
            return [{"id": "r2", "availability": "available", "enabled": True}]
        if path == "/api/chat-endpoints/ep-1/principals":
            return []
        if path == "/api/chat-endpoints/ep-1/finish":
            return {"status": "active"}
        raise AssertionError(f"Unexpected call: {method} {path}")

    zulip_activation.activate_zulip_endpoints(
        fake_call, synced, operator_email="owner@example.com"
    )
    assert synced[0]["status"] == "active"
    assert synced[0]["action"] == "created+configure+resources+activated"
    assert synced[1]["status"] == "active"
    assert synced[1]["action"] == "unchanged"
    assert synced[2]["status"] == "attention"
