"""Human-readable and JSON printers for `campo host plan` and `doctor`."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any

from control_plane.common.constants import CheckResult


def print_plan(payload: dict[str, Any], *, as_json: bool) -> None:
    _show_plan(payload, as_json=as_json)
    if any(not entry["ok"] for entry in payload.get("readonly_mounts", [])):
        raise SystemExit(1)


def _show_host(payload: dict[str, Any]) -> None:
    print(f"Host: {payload['name']} ({payload['state_dir']})")
    for mount in payload.get("readonly_mounts", []):
        print(mount["detail"])


def _show_plan(payload: dict[str, Any], *, as_json: bool) -> None:
    """Print `campo host plan` output in JSON or plain-text format."""
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    _show_host(payload)
    pc = payload["paperclip"]
    print(f"Paperclip: {pc['public_url']} (port {pc['port']}, image {pc['image']})")
    hm = payload["hermes"]
    print(
        f"Hermes: runtime={hm['runtime']} listen_host={hm['listen_host']} "
        f"campo_rules={hm['include_campo_rules']}"
    )
    for warning in payload.get("warnings", []):
        print(f"WARNING: {warning}")
    for prof in hm["profiles"]:
        model_label = (
            f"{prof['model_key']} ({prof['model']})"
            if prof.get("model_key")
            else prof["model"]
        )
        print(f"  - {prof['id']} ({prof['role']}, port {prof['port']}): {model_label}")
    if payload["zulip"]["enabled"]:
        print(
            f"Zulip: {payload['zulip']['url']} (ingress={payload['zulip']['ingress']})"
        )
    disc = payload.get("discussions", {})
    if disc.get("enabled"):
        print(
            f"Discussions: moderator={disc['moderator']} ({disc['moderator_model']}) "
            f"min_rounds={disc['default_min_rounds']} max_turns={disc['default_max_turns']}"
        )
    if payload["git_provider"]["kind"] != "none":
        gp = payload["git_provider"]
        print(f"Git provider: {gp['kind']} ({gp['repository']})")
    if payload["delivery"]["enabled"]:
        dl = payload["delivery"]
        print(
            f"Delivery: pool={dl['reviewer_pool']} every {dl['interval_minutes']} min"
        )
    if payload["scorecard"]["enabled"]:
        sc = payload["scorecard"]
        print(f"Scorecard: every {sc['interval_minutes']} min")


def print_doctor(results: list[CheckResult], *, as_json: bool) -> None:
    """Print `campo host doctor` check results in JSON or plain-text format."""
    if as_json:
        print(json.dumps([asdict(r) for r in results], indent=2, sort_keys=True))
        return
    for r in results:
        mark = "FAIL" if not r.ok else "WARN" if r.warning else "OK"
        print(f"[{mark}] {r.component} | {r.check}: {r.detail}")
        if not r.ok and r.fix:
            print(f"       fix: {r.fix}")
