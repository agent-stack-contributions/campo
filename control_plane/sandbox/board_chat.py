"""Enroll the reference board's profiles in a private Zulip channel."""

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from control_plane.chat.zulip import (
    QUIET_ZULIP_DISPLAY as QUIET_ZULIP_DISPLAY,
)
from control_plane.chat.zulip import (
    ZULIP_PROFILE_CONFIG as ZULIP_PROFILE_CONFIG,
)
from control_plane.chat.zulip import (
    apply_zulip_config as apply_zulip_config,
)
from control_plane.sandbox import hermes_dashboard, managed_models, team
from control_plane.sandbox.release import ROOT
from control_plane.sandbox.services import Api, ApiError, container, docker, wait

CHANNEL = "Campo Board"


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
    instructions = (ROOT / "components/governance/board/secretary.md").read_text()
    hermes_dashboard.put_soul(
        managed_models.slot_for(directory, agent),
        "paperclip-" + agent["id"],
        instructions,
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
