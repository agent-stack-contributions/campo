"""Zulip transport for the existing organization authority."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import socket
import ssl
import threading
from contextlib import closing
from datetime import UTC, datetime
from http.client import HTTPSConnection
from typing import Any
from urllib.parse import urlencode

from ad_hoc import FOLLOWUP_PREFIX
from board_governance import BALLOTS, HEADERS, Governance, read, rows, topic_link
from control import (
    Control,
    Rejected,
    department_open,
    event,
    held,
    job,
    load,
    require,
    store,
    tools,
)

EXPERT_ADMIN_SETTINGS = (
    "can_administer_channel_group",
    "can_add_subscribers_group",
    "can_remove_subscribers_group",
    "can_subscribe_group",
    "can_move_messages_out_of_channel_group",
    "can_resolve_topics_group",
)


class LocalHTTPS(HTTPSConnection):
    def __init__(self, layout: dict[str, Any], context: ssl.SSLContext) -> None:
        super().__init__(
            layout["tls_host"],
            port=layout.get("lan_port", 443),
            timeout=8,
            context=context,
        )
        self.address = layout["lan_address"]
        self.tls_context = context

    def connect(self) -> None:
        connection = socket.create_connection((self.address, self.port), self.timeout)
        with connection:
            self.sock = self.tls_context.wrap_socket(
                connection, server_hostname=self.host
            )


class ZulipAuthority:
    def __init__(
        self,
        control: Control,
        layout: dict[str, Any],
        credential: str,
        certificate: str,
        paperclip: str,
    ) -> None:
        self.layout = layout
        self.control = control
        self.governance = Governance(control, layout)
        self.auth = (
            "Basic "
            + base64.b64encode(f"{layout['email']}:{credential}".encode()).decode()
        )
        self.tls = ssl.create_default_context(cafile=certificate)
        self.lock = threading.Lock()
        self.users = {actor: int(user) for user, actor in layout["accounts"].items()}
        self.paperclip = paperclip.rstrip("/")

    def api(self, path: str, method: str = "GET", **fields: Any) -> Any:
        encoded = urlencode(fields)
        path = "/api/v1/" + path
        if method == "GET" and encoded:
            path += "?" + encoded
        with closing(LocalHTTPS(self.layout, self.tls)) as client:
            client.request(
                method,
                path,
                None if method == "GET" else encoded,
                {
                    "Authorization": self.auth,
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
            response = client.getresponse()
            value = json.loads(response.read())
            if response.status == 429 or response.status >= 500:
                raise OSError(f"Zulip temporarily unavailable ({response.status})")
            if response.status >= 400 or value.get("result") != "success":
                raise Rejected(
                    f"Zulip refused {method} ({response.status}, {value.get('code', 'unknown')})"
                )
            return value

    def messages(
        self, narrow: Any, anchor: Any = "newest", before: Any = 40, after: Any = 0
    ) -> Any:
        encoded = [{"operator": term, "operand": operand} for term, operand in narrow]
        return self.api(
            "messages",
            narrow=json.dumps(encoded),
            anchor=anchor,
            num_before=before,
            num_after=after,
            apply_markdown="false",
        )["messages"]

    def message(self, message_id: int) -> Any:
        return self.api(f"messages/{int(message_id)}", apply_markdown="false")[
            "message"
        ]

    def post(self, channel: int, topic: Any, content: str) -> Any:
        for message in self.messages([["channel", channel], ["topic", topic]]):
            if (
                message["sender_id"] == self.layout["secretary_id"]
                and message["content"] == content
            ):
                return message["id"]
        message_id = self.api(
            "messages", "POST", type="stream", to=channel, topic=topic, content=content
        )["id"]
        landed = self.message(message_id)
        require(
            (landed["stream_id"], landed["subject"]) == (channel, topic),
            "published Zulip topic differs",
        )
        return message_id

    def dm(self, user: Any, content: str) -> Any:
        for message in self.messages([["dm", [user]]]):
            if (
                message["sender_id"] == self.layout["secretary_id"]
                and message["content"] == content
            ):
                return message["id"]
        return self.api(
            "messages", "POST", type="direct", to=json.dumps([user]), content=content
        )["id"]

    def write(self, kind: str, key: str, value: Any) -> None:
        with closing(self.control.connect()) as db, db:
            store(db, kind, key, value)

    def saved(self, kind: str, key: str) -> Any:
        with closing(self.control.connect()) as db:
            return read(db, kind, key)

    def project(self, kind: str) -> Any:
        with closing(self.control.connect()) as db:
            return rows(db, kind)

    def poll(self, name: Any, narrow: Any) -> None:
        cursor = self.saved("board-cursor", name)
        if cursor is None:
            latest = self.messages(narrow, before=1)
            cursor = latest[-1]["id"] if latest else 0
            self.write("board-cursor", name, cursor)
        for _ in range(10):
            batch = self.messages(narrow, anchor=cursor, before=0, after=100)
            batch = sorted(
                (row for row in batch if row["id"] > cursor), key=lambda row: row["id"]
            )
            for row in batch:
                content = row["content"].strip()
                header = content.partition("\n")[0]
                author = self.layout["accounts"].get(str(row["sender_id"]))
                if author and (content in BALLOTS or header in HEADERS):
                    try:
                        result = self.governance.ingest(row)
                        response = (
                            f"Recorded **{result.get('id', result.get('motion'))}**."
                        )
                    except (Rejected, ValueError, KeyError, TypeError):
                        response = "I couldn't accept this request. Check the format and eligibility in the board instructions."
                    # Votes and amendments are visible when the authority publishes the outcome.
                    if content not in BALLOTS and header != "Amend motion":
                        self.dm(
                            row["sender_id"],
                            f"{response}\n\nSubmission message: {row['id']}.",
                        )
                cursor = row["id"]
                self.write("board-cursor", name, cursor)
            if len(batch) < 100:
                return
        raise OSError("Zulip backlog is still being read")

    def members(self, channel: int) -> Any:
        return set(self.api(f"streams/{channel}/members")["subscribers"])

    def expert_administrators(self) -> Any:
        return {
            "direct_members": sorted(
                (self.users["chair"], self.layout["secretary_id"])
            ),
            "direct_subgroups": [],
        }

    def ensure_room(self, session: Any) -> Any:
        room = (
            session.get("room")
            or session["id"]
            + "-"
            + hashlib.sha256((self.auth + session["id"]).encode()).hexdigest()[:12]
        )
        if "room" not in session:
            session = {**session, "room": room}
            self.write("board-expert", session["id"], session)
        users = {self.users[actor] for actor in session["participants"]} | {
            self.layout["secretary_id"]
        }
        self.api(
            "users/me/subscriptions",
            "POST",
            subscriptions=json.dumps([{"name": room}]),
            principals=json.dumps(sorted(users)),
            invite_only="true",
            history_public_to_subscribers="false",
            announce="false",
            **{
                key: json.dumps(self.expert_administrators())
                for key in EXPERT_ADMIN_SETTINGS
            },
        )
        channel = self.api("get_stream_id", stream=room)["stream_id"]
        self.verify_room(channel, users)
        url = topic_link(self.layout["web_url"], channel, "Discussion")
        body = f"**{session['title']}**\n\n{session['context']}\n\n**Question**\n\n{session['question']}"
        if session["source"]:
            body += f"\n\n[Source supplied by the convener]({session['source']})"
        root = self.post(channel, "Discussion", body)
        self.dm(
            self.users[session["convener"]],
            f"Your [expert session]({url}) is open. Its ID is `{session['id']}`.",
        )
        with closing(self.control.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = load(db, "board-expert", session["id"])
            if current["state"] == "requested":
                current.update(state="open", channel=channel, root=root, url=url)
                store(db, "board-expert", current["id"], current)

    def verify_room(self, channel: int, users: Any) -> Any:
        subscription = next(
            (
                row
                for row in self.api("users/me/subscriptions")["subscriptions"]
                if row["stream_id"] == channel
            ),
            None,
        )
        if subscription is None:
            raise Rejected("expert channel privacy differs")
        require(
            subscription["invite_only"]
            and not subscription["history_public_to_subscribers"],
            "expert channel privacy differs",
        )
        admin = self.expert_administrators()
        require(
            all(
                isinstance(subscription.get(key), dict)
                and sorted(subscription[key]["direct_members"])
                == admin["direct_members"]
                and subscription[key]["direct_subgroups"] == []
                for key in EXPERT_ADMIN_SETTINGS
            ),
            "expert channel administration differs",
        )
        require(self.members(channel) == users, "expert channel membership differs")

    def execute(self, action: Any) -> Any:
        key, route = action["id"], action["route"]
        with closing(self.control.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            action = load(db, "board-action", key)
            if action["state"] != "approved":
                return
            try:
                require(
                    not held(db, key)
                    and all(department_open(db, dept) for dept in action["affected"]),
                    "decision or affected department is held",
                )
                args = action["arguments"]
                actor = self.control.policy["actors"][action["owner"]]
                if route == "tool-promote":
                    tool = load(db, "tool", args["id"])
                    require(
                        tool["artifact_sha256"] == args["artifact"],
                        "approved tool revision changed",
                    )
                    effect = tools(
                        db,
                        self.control.policy,
                        action["owner"],
                        route,
                        {"id": args["id"]},
                    )["status"]
                elif route == "delegate":
                    effect = job(db, actor, action["owner"], route, args)["status"]
                else:
                    require(
                        route == "resolve-expert-topic",
                        "execution route is unavailable",
                    )
                    session = load(db, "board-expert", args["session"])
                    require(
                        session["state"] == "closed"
                        and action["owner"]
                        in {session["convener"], "chair", "chief-of-staff"},
                        "expert session is outside action scope",
                    )
                    users = {self.users[seat] for seat in session["participants"]} | {
                        self.layout["secretary_id"]
                    }
                    self.verify_room(session["channel"], users)
                    root = self.message(session["root"])
                    require(
                        root["stream_id"] == session["channel"]
                        and root["sender_id"] == self.layout["secretary_id"],
                        "expert discussion root differs",
                    )
                    if root["subject"] == "Discussion":
                        self.api(
                            f"messages/{session['root']}",
                            "PATCH",
                            topic="✔ Discussion",
                            propagate_mode="change_all",
                        )
                    require(
                        self.message(session["root"])["subject"] == "✔ Discussion",
                        "Zulip did not confirm resolution",
                    )
                    effect = "private Zulip topic resolved"
                action.update(state="completed", result=effect)
            except Rejected as error:
                action.update(state="blocked", result=str(error))
            store(db, "board-action", key, action)
            event(db, "board-executor", route, key, action)

    def publish(self) -> Any:
        channel = self.layout["channel"]
        items = {item["id"]: item for item in self.project("board-item")}
        motions = self.project("board-motion")
        self.publish_motions(channel, motions)
        self.publish_meetings(channel)
        self.publish_minutes(channel, items, motions)

    def publish_meetings(self, channel: int) -> None:
        for session in self.project("board-session"):
            if not session.get("ad_hoc"):
                continue
            key = session["id"]
            if session["state"] == "open" and not self.saved(
                "board-publication", f"{key}:open"
            ):
                lead = self.layout["meeting_lead"]
                roster = self.control.policy["actors"]
                heads = ", ".join(
                    f"{roster[seat]['name']} (Zulip ID {self.users[seat]})"
                    for seat in sorted(self.governance.heads)
                )
                secretary = self.layout["meeting_secretary_id"]
                seat = self.layout["accounts"][str(secretary)]
                name = roster[seat]["name"]
                message = self.post(
                    channel,
                    session["topic"],
                    f"{self.mention(lead)} Please lead this discussion. Invite the "
                    f"heads to respond here: {heads}. Use a Zulip mention when asking "
                    "someone to take a turn. Ask the secretary for minutes when ready "
                    f"to close: {name} (Zulip ID {secretary}).",
                )
                self.write("board-publication", f"{key}:open", message)
            if session["state"] == "closed" and not self.saved(
                "board-publication", f"{key}:minutes"
            ):
                self.publish_meeting_close(channel, session)

    def mention(self, seat: str) -> str:
        name = self.control.policy["actors"][seat]["name"]
        return f"@**{name}|{self.users[seat]}**"

    def publish_meeting_close(self, channel: int, session: dict[str, Any]) -> None:
        key = session["id"]
        url = topic_link(
            self.layout["web_url"],
            channel,
            session["topic"],
            session["minutes_message"],
        )
        body = f"**Meeting closed** · [Secretary's minutes]({url})"
        if "assignee" in session:
            with closing(self.control.connect()) as db:
                delivered = db.execute(
                    "SELECT delivered FROM outbox WHERE id=?",
                    (FOLLOWUP_PREFIX + key,),
                ).fetchone()
            if not delivered or not delivered[0]:
                return
            issue = delivered[0]
            body += f" · [Paperclip {issue}]({self.paperclip}/issues/{issue})"
        message = self.post(channel, session["topic"], body)
        self.write("board-publication", f"{key}:minutes", message)

    def publish_motions(self, channel: int, motions: list[dict[str, Any]]) -> None:
        for motion in motions:
            state = motion["state"]
            marker = f"{motion['id']}:{state}"
            if self.saved("board-publication", marker):
                continue
            if state == "voting":
                body = (
                    f"**Motion**\n\n{motion['motion']}\n\n**Alternative**\n\n{motion['alternatives']}\n\n"
                    "Standing heads can post `Vote approve`, `Vote decline` or `Vote abstain` on its own line "
                    f"in a separate message. The board needs {self.governance.approvals_required} approvals. "
                    f"Voting closes when all {len(self.governance.heads)} heads vote or at {motion['deadline']}."
                )
                if motion["week"].startswith("meeting-"):
                    discussion = topic_link(
                        self.layout["web_url"], channel, motion["topic"]
                    )
                    head_mentions = " ".join(
                        self.mention(seat) for seat in sorted(self.governance.heads)
                    )
                    body += f"\n\n{head_mentions}\n[Meeting discussion]({discussion})"
            elif state == "superseded":
                body = f"**Superseded.** {motion['amendment_reason']} Please vote in the new revision."
            else:
                roster = self.control.policy["actors"]
                votes = {row["seat"]: row["vote"] for row in motion["ballots"]}
                ballots = "\n".join(
                    f"- {roster[seat]['name']} · {votes.get(seat, 'no ballot')}"
                    for seat in sorted(roster)
                    if seat in self.layout["standing_heads"]
                )
                body = f"**Decision · {state.capitalize()}**\n\n{motion['motion']}\n\n{ballots}"
                if state == "owner decision":
                    body += "\n\nThe board recommends this proposal. It still requires the owner's decision."
                if motion.get("owner_reason"):
                    body += f"\n\n**Owner's reason**\n\n{motion['owner_reason']}"
            message = self.post(channel, motion["vote_topic"], body)
            self.write("board-publication", marker, message)

    def publish_minutes(
        self, channel: int, items: dict[str, Any], motions: list[dict[str, Any]]
    ) -> None:
        for session in self.project("board-session"):
            marker = f"{session['id']}:minutes"
            if (
                session.get("ad_hoc")
                or session["state"] != "closed"
                or self.saved("board-publication", marker)
            ):
                continue
            decisions = []
            pending = False
            for entry in session["agenda"]:
                item = items[entry["id"]]
                latest = next(
                    (
                        motion
                        for motion in reversed(motions)
                        if motion["item"] == item["id"]
                        and motion["week"] == session["id"]
                    ),
                    None,
                )
                if latest:
                    url = topic_link(
                        self.layout["web_url"], channel, latest["vote_topic"]
                    )
                    line = f"- [{item['title']}]({url}) · {latest['state']}"
                    action = self.saved("board-action", latest["id"])
                    if action:
                        with closing(self.control.connect()) as db:
                            delivered = db.execute(
                                "SELECT delivered FROM outbox WHERE id=?",
                                (f"commitment-board-{latest['id']}",),
                            ).fetchone()
                        if (
                            action["state"] == "approved"
                            or not delivered
                            or not delivered[0]
                        ):
                            pending = True
                        else:
                            issue = f"[{delivered[0]}]({self.paperclip}/issues/{delivered[0]})"
                            line += (
                                f" · {issue} · {action['state']}: {action['result']}"
                            )
                    decisions.append(line)
                else:
                    decisions.append(
                        f"- {item['title']} · {item.get('discussion_outcome', 'discussion complete')}"
                    )
            if pending:
                continue
            body = "**Final decisions and follow-ups**\n\n" + (
                "\n".join(decisions) or "No items were ready for the board."
            )
            post = self.post(channel, session["topic"], body)
            if session["agenda"]:
                page = topic_link(
                    self.layout["web_url"], channel, session["topic"], post
                )
                self.dm(
                    self.users["chair"],
                    f"[Board decisions and follow-ups]({page})\n\n"
                    + "\n".join(decisions),
                )
            self.write("board-publication", marker, post)

    def synchronize(self) -> None:
        with self.lock:
            self.poll("channel", [["channel", self.layout["channel"]]])
            self.poll("direct", [["is", "dm"]])
            self.governance.tally(datetime.now(UTC))
            for session in self.project("board-expert"):
                if session["state"] == "requested":
                    try:
                        self.ensure_room(session)
                    except Rejected:
                        logging.exception(
                            "Could not open expert channel %s", session["id"]
                        )
            for action in self.project("board-action"):
                if action["state"] == "approved":
                    self.execute(action)
            self.publish()
