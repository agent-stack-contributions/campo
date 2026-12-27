"""Schema alignment tests matching live Paperclip + Zulip 12.x responses."""

from __future__ import annotations

from typing import Any

from control_plane.host import zulip_activation


def test_real_paperclip_resource_and_principal_shapes() -> None:
    """Match live Paperclip Zulip payloads (`label` on resources, no isBot/kind)."""
    resources: list[dict[str, Any]] = [
        {
            "id": "res-general",
            "endpointId": "ep-live",
            "label": "#general",
            "type": "channel",
            "availability": "available",
            "enabled": False,
        },
        {
            "id": "res-design",
            "endpointId": "ep-live",
            "label": "#design",
            "type": "channel",
            "availability": "available",
            "enabled": False,
        },
    ]
    linked_state: dict[str, Any] = {
        "id": "prin-live",
        "principalId": "prin-live",
        "externalLabel": "Fixture Owner",
        "externalDetail": "@owner@fixture.local",
        "status": "pending",
        "paperclipUserId": None,
        "paperclipUserLabel": None,
    }

    def fake_call(path: str, body: Any = None, method: str | None = None) -> Any:
        if path == "/api/chat-endpoints/ep-live/resources" and method is None:
            return list(resources)
        if path == "/api/chat-endpoints/ep-live/resources" and method == "PUT":
            for entry in resources:
                match = next(r for r in body["resources"] if r["id"] == entry["id"])
                entry["enabled"] = match["enabled"]
            return list(resources)
        if path == "/api/chat-endpoints/ep-live/principals":
            return [dict(linked_state)]
        if path == "/api/chat-endpoints/ep-live/principals/prin-live/link-intent":
            return {"token": "tok-live"}
        if path == "/api/chat-identity-links/confirm":
            assert body == {"token": "tok-live"}
            linked_state["id"] = "link-row-uuid"
            linked_state["status"] = "linked"
            linked_state["paperclipUserId"] = "user-owner"
            return {"status": "linked"}
        raise AssertionError(f"Unexpected call: {method} {path}")

    assert zulip_activation.sync_endpoint_resources(fake_call, "ep-live") is True
    assert all(r["enabled"] for r in resources)
    resources[1]["enabled"] = False
    assert zulip_activation.sync_endpoint_resources(fake_call, "ep-live") is False
    assert resources[1]["enabled"] is False

    # Masked Zulip sender_email must fail closed without issuing a link intent.
    linked_state["externalDetail"] = "@user8@zulip.fixture.local"
    assert (
        zulip_activation.link_operator_principal(
            fake_call, "ep-live", "owner@fixture.local"
        )
        is False
    )

    # Unmasked email links cleanly and switches `id` to the link-row UUID.
    linked_state["externalDetail"] = "@owner@fixture.local"
    assert (
        zulip_activation.link_operator_principal(
            fake_call, "ep-live", "owner@fixture.local"
        )
        is True
    )
    assert linked_state["id"] == "link-row-uuid"
    assert linked_state["principalId"] == "prin-live"
    assert (
        zulip_activation.link_operator_principal(
            fake_call, "ep-live", "owner@fixture.local"
        )
        is False
    )
