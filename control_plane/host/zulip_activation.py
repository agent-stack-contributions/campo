"""Automate Paperclip Zulip stream enabling, operator linking, and activation.

On a connected host where Paperclip owns Zulip bot credentials, newly created
endpoints start in `verifying` with newly created streams disabled until an
operator opens the Paperclip UI, links their Zulip account, and completes the
verification test. These helpers automate the idempotent parts through
Paperclip's documented HTTP APIs without modifying the database directly.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from control_plane.clients.http import ClientError
from control_plane.clients.paperclip import Call


def _ep_path(endpoint_id: str, suffix: str = "") -> str:
    return f"/api/chat-endpoints/{quote(endpoint_id, safe='')}{suffix}"


def _extract_link_token(intent: Any) -> str | None:
    if not isinstance(intent, dict):
        return None
    direct = intent.get("token")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    nested = intent.get("linkIntent")
    if isinstance(nested, dict) and isinstance(nested.get("token"), str):
        token: str = nested["token"].strip()
        if token:
            return token
    confirm_url = intent.get("confirmationUrl")
    if isinstance(confirm_url, str) and confirm_url:
        values = parse_qs(urlparse(confirm_url).query).get("token", [])
        if values and values[0].strip():
            return values[0].strip()
    return None


def sync_endpoint_resources(call: Call, endpoint_id: str) -> bool:
    """Enable every available Zulip stream discovered on a Paperclip endpoint."""
    resources = call(_ep_path(endpoint_id, "/resources"))
    if not isinstance(resources, list) or not resources:
        return False
    needs_update = any(
        isinstance(row, dict)
        and isinstance(row.get("id"), str)
        and row.get("availability") == "available"
        and row.get("enabled") is False
        for row in resources
    )
    if not needs_update:
        return False
    payload = [
        {
            "id": row["id"],
            "enabled": (
                True
                if row.get("availability") == "available"
                else bool(row.get("enabled"))
            ),
        }
        for row in resources
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    ]
    call(_ep_path(endpoint_id, "/resources"), {"resources": payload}, method="PUT")
    return True


def link_operator_principal(call: Call, endpoint_id: str, operator_email: str) -> bool:
    """Link the Paperclip operator's matching Zulip principal if seen and unlinked."""
    target = operator_email.strip().lower()
    if not target:
        return False
    principals = call(_ep_path(endpoint_id, "/principals"))
    if not isinstance(principals, list):
        return False
    for principal in principals:
        if not isinstance(principal, dict):
            continue
        detail = str(principal.get("externalDetail") or "").strip().lstrip("@").lower()
        if detail != target:
            continue
        if principal.get("status") == "linked" or principal.get("paperclipUserId"):
            return False
        # Once a pending link intent exists, Paperclip places the link-row UUID
        # in `id` and keeps the stable principal UUID in `principalId`. Always
        # prefer `principalId` so re-running link-intent never returns HTTP 404.
        principal_id = principal.get("principalId") or principal.get("id")
        if not isinstance(principal_id, str) or not principal_id.strip():
            return False
        intent = call(
            _ep_path(
                endpoint_id, f"/principals/{quote(principal_id, safe='')}/link-intent"
            ),
            {},
        )
        token = _extract_link_token(intent)
        if not token:
            return False
        call("/api/chat-identity-links/confirm", {"token": token})
        return True
    return False


def try_activate_verifying_endpoint(
    call: Call, endpoint_id: str, *, operator_email: str | None
) -> tuple[str | None, bool]:
    """Attempt to link the operator and activate a `verifying` Zulip endpoint.

    Returns `(new_status_or_none, linked_operator)`.
    """
    linked = (
        link_operator_principal(call, endpoint_id, operator_email)
        if operator_email
        else False
    )
    # Paperclip's `/finish` route skips the manual test-message handshake on
    # builds that include Zulip in its allowlist; older builds respond HTTP 409
    # or 403, in which case fall back to completing an existing test round-trip.
    try:
        finished = call(_ep_path(endpoint_id, "/finish"), {})
    except ClientError as exc:
        if exc.status not in (403, 409):
            raise
    else:
        status = finished.get("status") if isinstance(finished, dict) else None
        if status == "active":
            return "active", linked

    status_info = call(_ep_path(endpoint_id, "/test-status"))
    received = isinstance(status_info, dict) and bool(
        status_info.get("messageReceivedAt")
    )
    if not received:
        return None, linked
    try:
        tested = call(_ep_path(endpoint_id, "/test"), {})
    except ClientError as exc:
        if exc.status == 409:
            return None, linked
        raise
    new_status = tested.get("status") if isinstance(tested, dict) else None
    return (new_status if isinstance(new_status, str) else None), linked


def activate_zulip_endpoints(
    call: Call,
    synced: list[dict[str, Any]],
    *,
    operator_email: str | None = None,
) -> list[dict[str, Any]]:
    """Enable discovered streams and try activating verifying endpoints in place."""
    for item in synced:
        endpoint_id = item.get("endpoint_id")
        if not isinstance(endpoint_id, str) or not endpoint_id:
            continue
        if item.get("status") not in ("verifying", "active"):
            continue
        if sync_endpoint_resources(call, endpoint_id):
            item["action"] = f"{item.get('action', 'unchanged')}+resources"
        if item.get("status") == "verifying":
            new_status, linked = try_activate_verifying_endpoint(
                call, endpoint_id, operator_email=operator_email
            )
            if linked:
                item["action"] = f"{item.get('action', 'unchanged')}+linked"
            if new_status is not None:
                item["status"] = new_status
                if new_status == "active":
                    item["action"] = f"{item.get('action', 'unchanged')}+activated"
    return synced
