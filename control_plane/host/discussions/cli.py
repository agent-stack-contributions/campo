"""CLI for starting, watching, inspecting, and replaying moderated roundtables."""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Any

from control_plane.discussions.clients import (
    HermesEndpoint,
    HermesRunClient,
    PaperclipCrossPoster,
    ZulipBotAuth,
    ZulipDiscussionClient,
)
from control_plane.discussions.moderator import OpenAICompatModerator
from control_plane.discussions.protocol import (
    ACTIVE_DISCUSSION_MODES,
    RoundtablePolicy,
    build_roundtable_spec,
)
from control_plane.discussions.runner import (
    ParticipantRuntime,
    RoundtableRunner,
    RunnerOptions,
    RunnerServices,
    replay_discussion,
)
from control_plane.discussions.store import DiscussionStore
from control_plane.host.config import load as load_host_config
from control_plane.host.discussions.config import discussions_runtime_manifest
from control_plane.host.paperclip_tools import read_env_file_value


def _read_secret(path_str: str | None, key: str) -> str:
    # Read ambient environment variables only when no per-identity env file is
    # configured; when a file path is provided, fail closed instead of silently
    # falling back to another identity's credential in the environment.
    if path_str is None:
        return os.environ.get(key, "").strip()
    path = Path(path_str)
    if not path.is_file():
        return ""
    value = read_env_file_value(path, key)
    return value.strip() if value else ""


def _resolve_moderator_key(env_file: str | None, env_key: str) -> str:
    # Allow an empty key only when no env file is configured (for unauthenticated
    # loopback endpoints). Fail closed when a configured file is missing or lacks
    # the key instead of sending silent 401 requests that fall back to round-robin.
    key = _read_secret(env_file, env_key)
    if env_file is not None and not key:
        raise ValueError(
            f"missing moderator credential {env_key!r} in env file {env_file}"
        )
    return key


def _load_manifest(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "runtime", None):
        raw = json.loads(Path(args.runtime).read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("runtime manifest must be a JSON object")
        return raw
    config = load_host_config(Path(args.config))
    if not config.zulip.discussions.enabled:
        raise ValueError(
            "zulip.discussions.enabled must be true in the host configuration"
        )
    # Build directly from the supplied host YAML so stale runtime.json files on
    # disk never override updated allowed_users, streams, or turn limits.
    return discussions_runtime_manifest(config)


def _build_runner(manifest: dict[str, Any]) -> tuple[RoundtableRunner, list[str]]:
    policy_raw = manifest["policy"]
    policy = RoundtablePolicy(
        default_mode=str(policy_raw["default_mode"]),
        default_min_rounds=int(policy_raw["default_min_rounds"]),
        default_max_turns=int(policy_raw["default_max_turns"]),
        hard_max_turns=int(policy_raw["hard_max_turns"]),
        round_one_timeout_seconds=int(policy_raw["round_one_timeout_seconds"]),
        turn_timeout_seconds=int(policy_raw["turn_timeout_seconds"]),
    )
    participants: list[ParticipantRuntime] = []
    for row in manifest["participants"]:
        hermes_key = _read_secret(row.get("hermes_env_file"), "API_SERVER_KEY")
        zulip_key = _read_secret(row.get("zulip_env_file"), "ZULIP_API_KEY")
        if not hermes_key or not zulip_key:
            raise ValueError(
                f"missing runtime API key for participant {row['id']!r}; check 0600 env files"
            )
        from control_plane.discussions.protocol import ParticipantInfo

        participants.append(
            ParticipantRuntime(
                info=ParticipantInfo(
                    id=str(row["id"]),
                    name=str(row["name"]),
                    role=str(row["role"]),
                    zulip_email=str(row["zulip_email"]),
                ),
                hermes=HermesEndpoint(
                    profile_id=str(row["id"]),
                    base_url=str(row["hermes_url"]),
                    api_key=hermes_key,
                ),
                zulip_auth=ZulipBotAuth(
                    email=str(row["zulip_email"]),
                    api_key=zulip_key,
                ),
            )
        )
    poster_id = str(manifest["moderator_poster_profile"])
    poster = next(p for p in participants if p.info.id == poster_id)
    mod_cfg = manifest["moderator"]
    mod_env_file = mod_cfg.get("env_file")
    mod_key = _resolve_moderator_key(
        str(mod_env_file) if mod_env_file is not None else None,
        str(mod_cfg["env_key"]),
    )
    moderator = OpenAICompatModerator(
        base_url=str(mod_cfg["base_url"]),
        api_key=mod_key,
        model=str(mod_cfg["model"]),
        backend_name=str(mod_cfg["backend_name"]),
        full_route_base_url=mod_cfg.get("full_route_base_url"),
    )
    pc_cfg = manifest.get("paperclip") or {}
    pc_email = _read_secret(pc_cfg.get("env_file"), "PAPERCLIP_OWNER_EMAIL")
    pc_pass = _read_secret(pc_cfg.get("env_file"), "PAPERCLIP_OWNER_PASSWORD")
    poster_pc = (
        PaperclipCrossPoster(
            api_url=str(pc_cfg["api_url"]),
            public_url=str(pc_cfg["public_url"]),
            company_id=str(pc_cfg["company_id"]),
            email=pc_email,
            password=pc_pass,
        )
        if pc_email and pc_pass and pc_cfg.get("company_id")
        else None
    )
    runner = RoundtableRunner(
        RunnerServices(
            zulip=ZulipDiscussionClient(
                str(manifest["zulip_api_url"]),
                host_header=manifest.get("zulip_host_header"),
            ),
            hermes=HermesRunClient(),
            moderator=moderator,
            store=DiscussionStore(Path(str(manifest["state_dir"]))),
        ),
        participants,
        RunnerOptions(
            policy=policy,
            moderator_poster_auth=poster.zulip_auth,
            human_emails=frozenset(
                str(e).lower() for e in manifest.get("human_emails", [])
            ),
            paperclip_poster=poster_pc,
        ),
    )
    streams = [str(s) for s in manifest.get("streams", [])]
    return runner, streams


def _cmd_start(args: argparse.Namespace) -> int:
    manifest = _load_manifest(args)
    runner, _ = _build_runner(manifest)
    policy_raw = manifest["policy"]
    policy = RoundtablePolicy(
        default_mode=str(policy_raw["default_mode"]),
        default_min_rounds=int(policy_raw["default_min_rounds"]),
        default_max_turns=int(policy_raw["default_max_turns"]),
        hard_max_turns=int(policy_raw["hard_max_turns"]),
        round_one_timeout_seconds=int(policy_raw["round_one_timeout_seconds"]),
        turn_timeout_seconds=int(policy_raw["turn_timeout_seconds"]),
    )
    from control_plane.discussions.protocol import ParticipantInfo

    available = [
        ParticipantInfo(
            id=str(row["id"]),
            name=str(row["name"]),
            role=str(row["role"]),
            zulip_email=str(row["zulip_email"]),
        )
        for row in manifest["participants"]
    ]
    params: dict[str, str] = {}
    if args.participants:
        params["participants"] = args.participants
    if args.min_rounds is not None:
        params["min_rounds"] = str(args.min_rounds)
    if args.max_turns is not None:
        params["max_turns"] = str(args.max_turns)
    if args.synthesizer:
        params["synthesizer"] = args.synthesizer
    if args.issue:
        params["issue"] = args.issue
    spec = build_roundtable_spec(
        mode=args.mode, policy=policy, available=available, params=params
    )
    result = runner.run_roundtable(
        stream=args.stream,
        topic=args.topic,
        opening_prompt=args.prompt,
        spec=spec,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def _cmd_watch(args: argparse.Namespace) -> int:
    manifest = _load_manifest(args)
    runner, streams = _build_runner(manifest)
    if not streams:
        raise ValueError("no streams configured under zulip.discussions.streams")
    interval = max(2, int(manifest["policy"].get("poll_interval_seconds", 10)))
    while True:
        runner.poll_once(streams)
        if args.once:
            return 0
        time.sleep(interval)


def _cmd_status(args: argparse.Namespace) -> int:
    manifest = _load_manifest(args)
    store = DiscussionStore(Path(str(manifest["state_dir"])))
    rows = store.list_discussions()
    if args.json:
        print(json.dumps(rows, indent=2, sort_keys=True))
        return 0
    if not rows:
        print("No roundtable discussions recorded yet.")
        return 0
    for row in rows:
        print(
            f"{row.get('discussion_id')} | {row.get('phase')} | "
            f"#{row.get('stream')} > {row.get('topic')} | "
            f"turns={row.get('completed_turns')} rounds={row.get('completed_rounds')}"
        )
    return 0


def _cmd_replay(args: argparse.Namespace) -> int:
    manifest = _load_manifest(args)
    store = DiscussionStore(Path(str(manifest["state_dir"])))
    logs = store.read_turn_logs(args.discussion_id)
    mod_cfg = manifest["moderator"]
    base_url = args.moderator_url or str(mod_cfg["base_url"])
    model = args.moderator_model or str(mod_cfg["model"])
    if args.moderator_key_env:
        # An explicit --moderator-key-env always reads from the environment and
        # fails closed when empty instead of reading the host env file.
        api_key = os.environ.get(args.moderator_key_env, "").strip()
        if not api_key:
            raise ValueError(
                f"missing moderator credential in environment variable "
                f"{args.moderator_key_env!r}"
            )
    elif args.moderator_url:
        # Never forward the live moderator's credential to an alternate URL
        # when the caller did not specify --moderator-key-env.
        api_key = ""
    else:
        raw_env = mod_cfg.get("env_file")
        api_key = _resolve_moderator_key(
            str(raw_env) if raw_env is not None else None,
            str(mod_cfg["env_key"]),
        )
    moderator = OpenAICompatModerator(
        base_url=base_url,
        api_key=api_key,
        model=model,
        backend_name="replay",
        full_route_base_url=(
            None if args.moderator_url else mod_cfg.get("full_route_base_url")
        ),
    )
    report = replay_discussion(logs, moderator)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="campo discuss",
        description="Start, watch, inspect, and replay moderated Zulip roundtables.",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    p_start = sub.add_parser("start", help="Start a moderated roundtable immediately")
    p_start.add_argument("config", type=Path, help="Path to host YAML configuration")
    p_start.add_argument("--stream", required=True, help="Zulip stream/channel name")
    p_start.add_argument("--topic", required=True, help="Zulip topic name")
    p_start.add_argument("--prompt", required=True, help="Opening question to debate")
    p_start.add_argument(
        "--mode", default="explore", help="|".join(ACTIVE_DISCUSSION_MODES)
    )
    p_start.add_argument("--participants", help="Comma-separated names or profile IDs")
    p_start.add_argument("--min-rounds", type=int, help="Minimum cross-exam rounds")
    p_start.add_argument("--max-turns", type=int, help="Maximum total turns")
    p_start.add_argument("--synthesizer", help="Participant name or ID for synthesis")
    p_start.add_argument("--issue", help="Optional Paperclip issue identifier or ID")

    p_watch = sub.add_parser("watch", help="Watch Zulip streams for roundtable posts")
    p_watch.add_argument("config", nargs="?", type=Path, help="Host YAML config path")
    p_watch.add_argument("--runtime", type=Path, help="Path to rendered runtime.json")
    p_watch.add_argument("--once", action="store_true", help="Run a single poll cycle")

    p_status = sub.add_parser("status", help="List recorded roundtable discussions")
    p_status.add_argument("config", type=Path, help="Path to host YAML configuration")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output")

    p_replay = sub.add_parser(
        "replay", help="Replay logged moderator decisions against another backend"
    )
    p_replay.add_argument("config", type=Path, help="Path to host YAML configuration")
    p_replay.add_argument("--discussion-id", required=True, help="Recorded ID")
    p_replay.add_argument("--moderator-url", help="Alternative OpenAI-compat base URL")
    p_replay.add_argument("--moderator-model", help="Alternative model name")
    p_replay.add_argument("--moderator-key-env", help="Env var holding API key")
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.action == "watch" and not args.config and not args.runtime:
        parser.exit(2, "campo discuss watch: provide either config or --runtime\n")
    try:
        dispatch = {
            "start": _cmd_start,
            "watch": _cmd_watch,
            "status": _cmd_status,
            "replay": _cmd_replay,
        }
        raise SystemExit(dispatch[args.action](args))
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(2, f"campo discuss: {exc}\n")
