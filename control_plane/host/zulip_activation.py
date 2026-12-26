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
    """Enable available Zulip streams only when none are enabled yet.

    Scoping auto-enabling to initial setup (zero enabled resources) avoids
    silently re-enabling streams an operator intentionally disabled in Paperclip.
    The trade-off is that streams added after initial setup stay opt-in in the
    Paperclip UI instead of being forced onto every bot during `campo host apply`.
    """
    resources = call(_ep_path(endpoint_id, "/resources"))
    if not isinstance(resources, list) or not resources:
        return False
    valid = [
        row
        for row in resources
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    ]
    if not valid or any(row.get("enabled") is True for row in valid):
        return False
    if not any(row.get("availability") == "available" for row in valid):
        return False
    payload = [
        {"id": row["id"], "enabled": row.get("availability") == "available"}
        for row in valid
    ]
    call(_ep_path(endpoint_id, "/resources"), {"resources": payload}, method="PUT")
    return True


def _is_matching_pending_operator(principal: Any, target_email: str) -> bool:
    if not isinstance(principal, dict):
        return False
    if principal.get("isBot") is True:
        return False
    if str(principal.get("kind") or "").strip().lower() == "bot":
        return False
    if principal.get("status") != "pending" or principal.get("paperclipUserId"):
        return False
    # For Zulip, Paperclip populates `externalDetail` as `"@" + sender_email`
    # from the Zulip server's authenticated message event (`sender_email` cannot
    # be forged by another user). Requiring the leading `@` plus an email `@`
    # rejects plain handles or changed display formats; if Paperclip alters the
    # format of `externalDetail`, auto-linking stops closed instead of matching
    # the wrong principal.
    raw_detail = principal.get("externalDetail")
    if not isinstance(raw_detail, str):
        return False
    detail = raw_detail.strip()
    if not detail.startswith("@"):
        return False
    stripped = detail[1:].strip().lower()
    return "@" in stripped and stripped == target_email


def link_operator_principal(call: Call, endpoint_id: str, operator_email: str) -> bool:
    """Link the Paperclip operator's unique pending non-bot Zulip principal."""
    target = operator_email.strip().lower()
    if not target or "@" not in target:
        return False
    principals = call(_ep_path(endpoint_id, "/principals"))
    if not isinstance(principals, list):
        return False
    matches = [p for p in principals if _is_matching_pending_operator(p, target)]
    if len(matches) != 1:
        # Fail closed when zero or multiple pending principals match so owner
        # authority is never attached to an ambiguous identity.
        return False
    principal = matches[0]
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
    # builds that include Zulip in its allowlist; older builds throw HTTP 409
    # Conflict ("Verify the connection before finishing setup"), while real
    # authorization rejections return HTTP 403 Forbidden. Narrow the fallback
    # to 409 so permission errors never look like an incomplete setup test;
    # re-check Paperclip `chat-channels.ts` `test()` before changing this.
    try:
        finished = call(_ep_path(endpoint_id, "/finish"), {})
    except ClientError as exc:
        if exc.status != 409:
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
        # Paperclip records `messageReceivedAt` on the first `@`-mention, but
        # `POST /test` still returns HTTP 409 (`chat_test_follow_up_missing` or
        # `chat_test_round_trip_incomplete`) until both an unmentioned follow-up
        # (`subscribed_message`) and the agent's published reply complete.
        # Swallowing 409 here keeps `campo host apply` idempotent while a test
        # round-trip is in flight instead of aborting apply; 5xx/auth errors
        # still propagate. Re-check Paperclip `chat-channels.ts` `test()` before
        # narrowing or removing this handler.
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
    """Enable initial streams, link the operator, and activate `verifying` endpoints."""
    for item in synced:
        endpoint_id = item.get("endpoint_id")
        if not isinstance(endpoint_id, str) or not endpoint_id:
            continue
        status = item.get("status")
        if status == "active":
            # On Paperclip builds supporting Zulip `/finish`, a fresh endpoint
            # can become `active` before any Zulip message creates a pending
            # principal. Keep running operator linking on `active` endpoints
            # while leaving stream resources untouched so operator disables persist.
            if operator_email and link_operator_principal(
                call, endpoint_id, operator_email
            ):
                item["action"] = f"{item.get('action', 'unchanged')}+linked"
            continue
        if status != "verifying":
            continue
        if sync_endpoint_resources(call, endpoint_id):
            item["action"] = f"{item.get('action', 'unchanged')}+resources"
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
