"""Reconcile and verify Paperclip-owned Zulip chat endpoints for connected hosts."""

from __future__ import annotations

import ipaddress
import os
import stat
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

from control_plane.clients.http import ClientError
from control_plane.clients.paperclip import Call, paperclip_owner
from control_plane.common.constants import CheckResult
from control_plane.host.paperclip_tools import check_env_file_key, read_env_file_value
from control_plane.host.zulip import ZulipConfig, resolve_paperclip_agent_mentions

if TYPE_CHECKING:
    from control_plane.host.config import HermesProfile, HostConfig


def validate_zulip_proxy_upstream(
    zulip: ZulipConfig, *, runtime: str, internal_tls: bool
) -> None:
    """Validate `zulip.proxy_upstream` against host runtime and TLS settings."""
    if not zulip.enabled or zulip.proxy_upstream is None:
        return
    if zulip.ingress != "paperclip":
        raise ValueError(
            "zulip.proxy_upstream is only supported when zulip.ingress is paperclip"
        )
    if runtime != "container" or not internal_tls:
        raise ValueError(
            "zulip.proxy_upstream requires hermes.runtime: 'container' with "
            "hermes.internal_tls: true"
        )
    if zulip.internal_url is not None:
        raise ValueError(
            "zulip.proxy_upstream cannot be combined with zulip.internal_url"
        )
    parsed = urlsplit(zulip.url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(
            "zulip.proxy_upstream requires an https:// zulip.url with a hostname"
        )
    if parsed.port not in (None, 443):
        raise ValueError(
            "zulip.proxy_upstream requires zulip.url to use HTTPS port 443"
        )
    try:
        ipaddress.ip_address(parsed.hostname)
    except ValueError:
        return
    raise ValueError(
        "zulip.proxy_upstream requires zulip.url to use a DNS hostname, not an IP address"
    )


def _zulip_profiles(config: HostConfig) -> list[HermesProfile]:
    if not config.zulip.enabled:
        return []
    return [
        profile
        for profile in config.hermes.profiles
        if profile.zulip is not None and profile.zulip.enabled
    ]


def _profile_company_and_agent(
    config: HostConfig, profile: HermesProfile
) -> tuple[str, str]:
    pp = profile.paperclip
    agent_id = pp.agent_id if pp is not None else None
    company_id = (
        pp.company_id
        if pp is not None and pp.company_id is not None
        else config.paperclip.company_id
    )
    if not agent_id or not company_id:
        raise ValueError(
            f"hermes profile {profile.id!r} requires paperclip.agent_id and company_id "
            "for Paperclip Zulip ingress"
        )
    return company_id, agent_id


def _profile_zulip_api_key(profile: HermesProfile) -> str:
    # Under Paperclip ingress, Paperclip owns Zulip bot access. Keep ZULIP_API_KEY
    # in a separate host-only zulip.env_file that is never mounted or sourced into
    # the Hermes runtime so agents cannot bypass Paperclip to call Zulip directly.
    zulip_env = profile.zulip.env_file if profile.zulip is not None else None
    if zulip_env is None:
        raise ValueError(
            f"hermes profile {profile.id!r} requires zulip.env_file pointing to a "
            "host-only 0600 file holding ZULIP_API_KEY"
        )
    ok, detail, fix = check_env_file_key(
        zulip_env,
        "ZULIP_API_KEY",
        fix_hint=f"Create 0600 {zulip_env} with ZULIP_API_KEY=<bot-key>.",
    )
    if not ok:
        raise ValueError(
            f"hermes profile {profile.id!r} zulip.env_file invalid: {detail}. {fix}"
        )
    api_key = read_env_file_value(zulip_env, "ZULIP_API_KEY")
    if not api_key:
        raise ValueError(
            f"hermes profile {profile.id!r} zulip.env_file is missing ZULIP_API_KEY"
        )
    return api_key


def resolve_owner_credentials(config: HostConfig) -> tuple[str, str] | None:
    """Resolve Paperclip board-owner email/password from environment or delivery env."""
    email = os.environ.get("PAPERCLIP_OWNER_EMAIL", "").strip()
    password = os.environ.get("PAPERCLIP_OWNER_PASSWORD", "").strip()
    delivery_env = config.delivery.env_file
    if (
        (not email or not password)
        and delivery_env is not None
        and delivery_env.is_file()
    ):
        # Match the secret-file boundary enforced on profile env files: delivery.env
        # holds persistent board-owner and API credentials, so refuse group/world-readable modes.
        mode = stat.S_IMODE(delivery_env.stat().st_mode)
        if mode != 0o600:
            raise ValueError(
                f"delivery.env_file has insecure mode {oct(mode)} ({delivery_env}); "
                f"run `chmod 0600 {delivery_env}` before reading Paperclip owner credentials"
            )
        if not email:
            email = (
                read_env_file_value(delivery_env, "PAPERCLIP_OWNER_EMAIL") or ""
            ).strip()
        if not password:
            password = (
                read_env_file_value(delivery_env, "PAPERCLIP_OWNER_PASSWORD") or ""
            ).strip()
    if email and password:
        return email, password
    return None


def _find_matching_endpoint(endpoints: Any, agent_id: str) -> dict[str, Any] | None:
    if not isinstance(endpoints, list):
        return None
    for endpoint in endpoints:
        if (
            isinstance(endpoint, dict)
            and endpoint.get("provider") == "zulip"
            and endpoint.get("assignedAgentId") == agent_id
            and endpoint.get("status") != "archived"
        ):
            return endpoint
    return None


def sync_zulip_endpoints(config: HostConfig, call: Call) -> list[dict[str, Any]]:
    """Ensure Paperclip chat connectors are enabled and Zulip endpoints are configured."""
    profiles = _zulip_profiles(config)
    if not profiles:
        return []
    call(
        "/api/instance/settings/experimental",
        {"enableChatConnectors": True},
        method="PATCH",
    )
    endpoints_by_company: dict[str, list[dict[str, Any]]] = {}
    results: list[dict[str, Any]] = []
    for profile in profiles:
        pz = profile.zulip
        if pz is None:
            continue
        company_id, agent_id = _profile_company_and_agent(config, profile)
        api_key = _profile_zulip_api_key(profile)
        if company_id not in endpoints_by_company:
            listed = call(f"/api/companies/{quote(company_id, safe='')}/chat-endpoints")
            endpoints_by_company[company_id] = (
                listed if isinstance(listed, list) else []
            )

        existing = _find_matching_endpoint(endpoints_by_company[company_id], agent_id)
        created = existing is None
        if existing is None:
            existing = call(
                f"/api/companies/{quote(company_id, safe='')}/chat-endpoints",
                {
                    "provider": "zulip",
                    "assignedAgentId": agent_id,
                    "name": f"{profile.name} (Zulip)",
                },
            )
            endpoints_by_company[company_id].append(existing)

        endpoint_id = str(existing["id"])
        chatmode = pz.chatmode if pz.chatmode is not None else config.zulip.chatmode
        dm_policy = pz.dm_policy if pz.dm_policy is not None else config.zulip.dm_policy
        allow_mentions, max_handoffs, window_seconds = resolve_paperclip_agent_mentions(
            config.zulip, pz
        )
        # Paperclip Zulip endpoints default allowUnlinkedPeople and allowGroupChats to
        # false (closed by default). dm_policy: allowlist keeps 1:1 DMs restricted to
        # Paperclip-linked accounts; omitting allowGroupChats preserves the closed
        # default and any operator choice made in the Paperclip UI.
        # Upstream Paperclip defaults allowAgentMentions to false, so Campo explicitly
        # enables it by default under `ingress: paperclip` so autonomous agent teams
        # collaborate out of the box, bounded by the rolling per-topic handoff limit.
        patched = call(
            f"/api/chat-endpoints/{quote(endpoint_id, safe='')}",
            {
                "requireAtMention": chatmode == "oncall",
                "allowDirectMessages": dm_policy != "disabled",
                "allowAgentMentions": allow_mentions,
                "maxAgentHandoffs": max_handoffs,
                "agentHandoffWindowSeconds": window_seconds,
            },
            method="PATCH",
        )
        current = patched if isinstance(patched, dict) else existing

        # Paperclip's /setup contract allows `configure` only from `draft`; `reconnect`
        # updates credentials and resets non-draft endpoints (`verifying`, `attention`,
        # or identity changes on `active`) back to `verifying` (wiping `testStartedAt`
        # and restarting the Zulip queue until re-tested). Because GET /chat-endpoints
        # never returns stored API keys, `active` and `verifying` endpoints with
        # matching siteUrl and botEmail skip /setup so routine `campo host apply` runs
        # do not disrupt live queues or in-progress setup tests; rotate active keys by
        # reconnecting in the Paperclip UI.
        site_url = config.zulip.internal_url or config.zulip.url
        same_identity = (
            current.get("status") in ("active", "verifying")
            and current.get("providerAccountId") == site_url
            and current.get("botUsername") == pz.email
        )
        if same_identity:
            action = "unchanged"
            final = current
        else:
            setup_action = (
                "configure" if current.get("status") == "draft" else "reconnect"
            )
            action = f"created+{setup_action}" if created else setup_action
            final = call(
                f"/api/chat-endpoints/{quote(endpoint_id, safe='')}/setup",
                {
                    "action": setup_action,
                    "credentials": {
                        "siteUrl": site_url,
                        "botEmail": pz.email,
                        "apiKey": api_key,
                    },
                },
            )

        setup_state = final.get("setup") if isinstance(final, dict) else None
        results.append(
            {
                "profile": profile.id,
                "endpoint_id": endpoint_id,
                "status": final.get("status") if isinstance(final, dict) else None,
                "step": (
                    setup_state.get("step") if isinstance(setup_state, dict) else None
                ),
                "action": action,
            }
        )
    return results


def sync_host_zulip_if_configured(config: HostConfig) -> list[dict[str, Any]]:
    """Sync Paperclip Zulip endpoints after `campo host apply` when owner auth is set."""
    profiles = _zulip_profiles(config)
    if not profiles:
        return []
    creds = resolve_owner_credentials(config)
    if creds is None:
        hint = (
            f"in {config.delivery.env_file} (0600) or the environment"
            if config.delivery.env_file is not None
            else "in your 0600 delivery.env_file or the environment"
        )
        print(
            "Paperclip Zulip endpoints were not synced automatically: set "
            f"PAPERCLIP_OWNER_EMAIL and PAPERCLIP_OWNER_PASSWORD {hint} so "
            "`campo host apply` registers every profile's Zulip bot automatically, "
            "or configure Zulip endpoints in the Paperclip UI."
        )
        return []
    email, password = creds
    origin = f"http://127.0.0.1:{config.paperclip.port}"
    call = paperclip_owner(
        origin, email, password, public_origin=config.paperclip.public_url
    )
    synced = sync_zulip_endpoints(config, call)
    for item in synced:
        print(
            f"Paperclip Zulip endpoint {item['profile']}: "
            f"status={item['status']} action={item['action']}"
        )
    if any(item["status"] == "verifying" for item in synced):
        print(
            "Confirm your operator Zulip identity link and send the test conversation "
            "in the Paperclip UI to activate verifying Zulip endpoints."
        )
    return synced


def _check_profile_zulip_env(profile: HermesProfile) -> list[CheckResult]:
    checks: list[CheckResult] = []
    zulip_env = profile.zulip.env_file if profile.zulip is not None else None
    if zulip_env is None:
        checks.append(
            CheckResult(
                f"zulip:{profile.id}:env",
                "credentials (ZULIP_API_KEY)",
                False,
                "zulip.env_file is not configured",
                "Set zulip.env_file to a host-only 0600 file holding ZULIP_API_KEY.",
            )
        )
    else:
        ok, detail, fix = check_env_file_key(
            zulip_env,
            "ZULIP_API_KEY",
            fix_hint="Create the host-only 0600 zulip.env_file holding ZULIP_API_KEY.",
        )
        checks.append(
            CheckResult(
                f"zulip:{profile.id}:env",
                f"credentials ({zulip_env.name})",
                ok,
                detail,
                fix,
            )
        )
    if profile.env_file is not None and profile.env_file.is_file():
        try:
            leaked = read_env_file_value(profile.env_file, "ZULIP_API_KEY") is not None
        except OSError:
            leaked = False
        if leaked:
            checks.append(
                CheckResult(
                    f"zulip:{profile.id}:boundary",
                    f"credential boundary ({profile.env_file.name})",
                    False,
                    "ZULIP_API_KEY is present in Hermes runtime env_file",
                    f"Move ZULIP_API_KEY out of {profile.env_file} into host-only zulip.env_file so Hermes cannot call Zulip directly.",
                )
            )
    return checks


def _evaluate_endpoint_check(
    config: HostConfig,
    profile: HermesProfile,
    agent_id: str,
    endpoint: dict[str, Any],
) -> CheckResult:
    status = str(endpoint.get("status") or "unknown")
    label = f"paperclip endpoint ({endpoint.get('botUsername') or agent_id})"
    if status != "active":
        fix = (
            "Confirm your Zulip identity link and complete the setup test in the Paperclip UI."
            if status == "verifying"
            else "Inspect endpoint health in Paperclip and re-run `campo host apply`."
        )
        return CheckResult(f"zulip:{profile.id}", label, False, f"status={status}", fix)
    from control_plane.host.zulip_health import evaluate_zulip_receiver_health

    poll_ok, poll_detail = evaluate_zulip_receiver_health(endpoint)
    if not poll_ok:
        return CheckResult(
            f"zulip:{profile.id}",
            label,
            False,
            f"status={status}, {poll_detail}",
            "Restart Paperclip or inspect Zulip event queue connectivity.",
        )
    if profile.zulip is None:
        return CheckResult(f"zulip:{profile.id}", label, True, f"status={status}", "")
    expected_mentions, expected_handoffs, expected_window_s = (
        resolve_paperclip_agent_mentions(config.zulip, profile.zulip)
    )
    actual_mentions = endpoint.get("allowAgentMentions")
    actual_handoffs = endpoint.get("maxAgentHandoffs")
    actual_window_s = endpoint.get("agentHandoffWindowSeconds")
    if actual_mentions is None:
        if expected_mentions:
            return CheckResult(
                f"zulip:{profile.id}",
                label,
                False,
                f"status={status}, endpoint does not expose allowAgentMentions",
                "Upgrade the Paperclip image and re-run `campo host apply`.",
            )
        return CheckResult(f"zulip:{profile.id}", label, True, f"status={status}", "")
    drift: list[str] = []
    if actual_mentions != expected_mentions:
        drift.append(
            f"allowAgentMentions={actual_mentions} (expected {expected_mentions})"
        )
    if actual_handoffs is not None and actual_handoffs != expected_handoffs:
        drift.append(
            f"maxAgentHandoffs={actual_handoffs} (expected {expected_handoffs})"
        )
    if actual_window_s is not None and actual_window_s != expected_window_s:
        drift.append(
            f"agentHandoffWindowSeconds={actual_window_s} (expected {expected_window_s})"
        )
    if drift:
        return CheckResult(
            f"zulip:{profile.id}",
            label,
            False,
            f"status={status}, policy drift: {', '.join(drift)}",
            "Run `campo host apply` to sync Zulip endpoint settings.",
        )
    state = "on" if expected_mentions else "off"
    detail = (
        f"status={status}, agent_mentions={state} "
        f"({expected_handoffs}/{expected_window_s // 60}m)"
    )
    return CheckResult(f"zulip:{profile.id}", label, True, detail, "")


def doctor_paperclip_zulip(config: HostConfig) -> list[CheckResult]:
    """Verify bot env files and Paperclip Zulip endpoints for `ingress: paperclip`."""
    checks: list[CheckResult] = []
    profiles = _zulip_profiles(config)
    for profile in profiles:
        checks.extend(_check_profile_zulip_env(profile))

    if not profiles:
        return checks

    try:
        creds = resolve_owner_credentials(config)
    except (OSError, ValueError) as exc:
        checks.append(
            CheckResult(
                "zulip:paperclip",
                "owner credentials",
                False,
                str(exc),
                "Ensure delivery.env_file is readable with mode 0600, or set PAPERCLIP_OWNER_EMAIL and PAPERCLIP_OWNER_PASSWORD.",
            )
        )
        return checks
    if creds is None:
        checks.append(
            CheckResult(
                "zulip:paperclip",
                "chat endpoints",
                True,
                "skipped live probe (set PAPERCLIP_OWNER_EMAIL and PAPERCLIP_OWNER_PASSWORD to verify Paperclip endpoints)",
                "",
            )
        )
        return checks

    email, password = creds
    origin = f"http://127.0.0.1:{config.paperclip.port}"
    try:
        call = paperclip_owner(
            origin, email, password, public_origin=config.paperclip.public_url
        )
        by_company: dict[str, list[dict[str, Any]]] = {}
        for profile in profiles:
            company_id, agent_id = _profile_company_and_agent(config, profile)
            if company_id not in by_company:
                listed = call(
                    f"/api/companies/{quote(company_id, safe='')}/chat-endpoints"
                )
                by_company[company_id] = listed if isinstance(listed, list) else []
            endpoint = _find_matching_endpoint(by_company[company_id], agent_id)
            if endpoint is None:
                checks.append(
                    CheckResult(
                        f"zulip:{profile.id}",
                        f"paperclip endpoint ({profile.zulip.email if profile.zulip else ''})",
                        False,
                        "not configured in Paperclip",
                        "Run `campo host apply` with PAPERCLIP_OWNER_EMAIL and PAPERCLIP_OWNER_PASSWORD set.",
                    )
                )
                continue
            checks.append(_evaluate_endpoint_check(config, profile, agent_id, endpoint))
    except (ClientError, OSError, ValueError) as exc:
        checks.append(
            CheckResult(
                "zulip:paperclip",
                "chat endpoints",
                False,
                str(exc),
                "Verify Paperclip is running and board-owner credentials are valid.",
            )
        )
    return checks
