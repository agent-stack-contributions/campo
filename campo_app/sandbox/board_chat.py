"""Enroll the reference board's profiles in a private Zulip channel."""

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from campo_app.sandbox import managed_models, organization, team
from campo_app.sandbox.release import ROOT
from campo_app.sandbox.services import Api, ApiError, container, docker, wait

CHANNEL = "Campo Board"

# Suppress Hermes tool-progress bubbles, intermediate narration turns, warning/busy
# notices, and restart banners in Zulip so board topics stay focused on decisions.
# These keys are tied to the pinned Hermes runtime (gateway/display_config.py
# OVERRIDEABLE_KEYS and gateway/config.py PlatformConfig); Hermes silently ignores
# unknown display keys or falls back to noisy defaults if a key is renamed. Before
# upgrading the pinned Hermes image, verify these keys against OVERRIDEABLE_KEYS
# and PlatformConfig.from_dict in the new image and check a live board reply for
# suppressed progress, narration, and restart notices.
QUIET_ZULIP_DISPLAY: dict[str, Any] = {
    "tool_progress": "off",
    "streaming": False,
    "interim_assistant_messages": False,
    "suppress_warning_notifications": True,
    "long_running_notifications": False,
    "busy_ack_detail": False,
    "busy_steer_ack_enabled": False,
}

ZULIP_PROFILE_CONFIG: dict[str, Any] = {
    "plugins": {"enabled": ["zulip"]},
    "gateway": {
        "platforms": {
            "zulip": {
                "enabled": True,
                "gateway_restart_notification": False,
            }
        }
    },
    "display": {"platforms": {"zulip": QUIET_ZULIP_DISPLAY}},
}


def apply_zulip_config(configuration: dict[str, Any]) -> None:
    """Merge the quiet Zulip platform and display defaults into a Hermes profile."""
    plugins = configuration.setdefault("plugins", {})
    enabled = list(plugins.get("enabled", []))
    if "zulip" not in enabled:
        enabled.append("zulip")
    plugins["enabled"] = enabled
    zulip_gateway = (
        configuration.setdefault("gateway", {})
        .setdefault("platforms", {})
        .setdefault("zulip", {})
    )
    zulip_gateway.update(ZULIP_PROFILE_CONFIG["gateway"]["platforms"]["zulip"])
    zulip_display = (
        configuration.setdefault("display", {})
        .setdefault("platforms", {})
        .setdefault("zulip", {})
    )
    zulip_display.update(QUIET_ZULIP_DISPLAY)


INSTALL_ADAPTER = """\
profile=/opt/data/profiles/$1
test -d "$profile"
mkdir -p "$profile/plugins/platforms"
ln -sfn /opt/agent-plugins/zulip "$profile/plugins/platforms/zulip"
"""

GATEWAY_STATE = """\
import json, sys
from pathlib import Path
file = Path(sys.argv[1]) / 'gateway_state.json'
if file.is_file():
    print(json.loads(file.read_text()).get('platforms', {}).get('zulip', {}).get('state'))
"""


def bot(api: Api, short: str, name: str, cert: Path) -> dict[str, Any]:
    path = "/api/v1/bots"

    def find() -> dict[str, Any] | None:
        return next(
            (
                row
                for row in api.object(path)["bots"]
                if row["username"].split("@")[0] == short + "-bot"
            ),
            None,
        )

    row = find()
    if row is None:
        api.call(
            path, {"full_name": name, "short_name": short, "bot_type": "1"}, form=True
        )
        row = find()
    if row is None:
        raise RuntimeError(f"Zulip did not register the {name} bot.")
    client = Api(api.origin, cert)
    client.authenticate(row["username"], row["api_key"])
    account = client.object("/api/v1/users/me")
    return {"id": account["user_id"], "email": row["username"], "key": row["api_key"]}


def channel(api: Api, users: list[int]) -> int:
    lookup = "/api/v1/get_stream_id?" + urlencode({"stream": CHANNEL})
    try:
        existing = api.object(lookup)["stream_id"]
    except ApiError as error:
        if error.status not in (400, 404):
            raise
    else:
        private_channel(api, existing)
    api.call(
        "/api/v1/users/me/subscriptions",
        {
            "subscriptions": json.dumps([{"name": CHANNEL}]),
            "principals": json.dumps(users),
            "invite_only": "true",
            "history_public_to_subscribers": "false",
            "announce": "false",
        },
        form=True,
    )
    channel_id: int = api.object(lookup)["stream_id"]
    private_channel(api, channel_id)
    members = api.object(f"/api/v1/streams/{channel_id}/members")["subscribers"]
    if not set(users) <= set(members):
        raise RuntimeError("The reference board's private channel is missing members.")
    return channel_id


def private_channel(api: Api, channel_id: int) -> None:
    value = api.object(f"/api/v1/streams/{channel_id}")["stream"]
    if not value["invite_only"] or value["history_public_to_subscribers"]:
        raise RuntimeError(
            "Campo Board must be a private channel with restricted history."
        )


def worker_container(directory: Path, slot: dict[str, Any]) -> tuple[int, str]:
    worker_id = next(
        uid for uid, port, _ in team.slots(directory.parent) if port == slot["port"]
    )
    return worker_id, container("paperclip", f"slot-{worker_id}")


def connection_state(worker: str, profile: str) -> str:
    return docker(
        "exec",
        worker,
        "/opt/hermes/.venv/bin/python",
        "-c",
        GATEWAY_STATE,
        f"/opt/data/profiles/{profile}",
    ).strip()


def connected(directory: Path, agent: dict[str, Any]) -> bool:
    slot = managed_models.slot_for(directory, agent)
    _, worker_name = worker_container(directory, slot)
    return connection_state(worker_name, "paperclip-" + agent["id"]) == "connected"


def worker(
    directory: Path,
    agent: dict[str, Any],
    environment: dict[str, str],
) -> None:
    slot = managed_models.slot_for(directory, agent)
    worker_id, worker = worker_container(directory, slot)
    profile = "paperclip-" + agent["id"]
    docker(
        "exec",
        "-i",
        "-u",
        str(worker_id),
        worker,
        "/bin/sh",
        "-ec",
        INSTALL_ADAPTER,
        "--",
        profile,
    )
    managed_models.restart_with(
        slot,
        {
            "slot": slot,
            "profile": profile,
            "config": ZULIP_PROFILE_CONFIG,
            "environment": environment,
        },
    )
    wait(
        f"{agent['name']} to connect to Zulip",
        lambda: connection_state(worker, profile),
        lambda value: value == "connected",
    )


def install_secretary(directory: Path, agent: dict[str, Any]) -> None:
    instructions = (ROOT / "recipes/board-governance/secretary.md").read_text()
    docker(
        "exec",
        "-i",
        container("paperclip", "server"),
        "node",
        "-e",
        organization.CONFIGURE_PROFILE,
        data=json.dumps(
            {
                "slot": managed_models.slot_for(directory, agent),
                "profile": "paperclip-" + agent["id"],
                "instructions": instructions,
            }
        ),
    )


def profile_env(
    account: dict[str, Any],
    origin: str,
    senders: str,
    home_channel: int | None = None,
) -> dict[str, str]:
    host = urlsplit(origin).hostname
    env = {
        "ZULIP_EMAIL": account["email"],
        "ZULIP_API_KEY": account["key"],
        "ZULIP_SITE": f"https://{host}",
        "ZULIP_STREAMS": CHANNEL,
        "ZULIP_CHATMODE": "oncall",
        "ZULIP_HISTORY_MODE": "always",
        "ZULIP_TOPIC_SESSIONS": "true",
        "ZULIP_DM_POLICY": "disabled",
        "ZULIP_ALLOWED_USERS": senders,
        "ZULIP_GROUP_POLICY": "allowlist",
        "ZULIP_GROUP_ALLOW_FROM": senders,
    }
    if home_channel is not None:
        # Setting the Zulip home channel stops Hermes from posting the repeated
        # "No home channel is set for Zulip" notice on every new board session.
        env["ZULIP_HOME_CHANNEL"] = str(home_channel)
    return env
