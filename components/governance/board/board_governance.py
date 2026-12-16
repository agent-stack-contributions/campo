"""Durable agenda, ballots and expert sessions for the private Zulip board."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import ad_hoc
import board_voting
from board_spec import (
    ACTIONS as ACTIONS,
)
from board_spec import (
    ALTERNATIVE_LIMIT as ALTERNATIVE_LIMIT,
)
from board_spec import (
    BALLOTS as BALLOTS,
)
from board_spec import (
    HEADERS as HEADERS,
)
from board_spec import (
    ITEM_TYPES as ITEM_TYPES,
)
from board_spec import (
    MOTION_LIMIT as MOTION_LIMIT,
)
from board_spec import (
    PROPOSAL_FIELDS as PROPOSAL_FIELDS,
)
from board_spec import (
    ZULIP_TOPIC_LIMIT as ZULIP_TOPIC_LIMIT,
)
from board_spec import (
    calendar as calendar,
)
from board_spec import (
    conveners as conveners,
)
from board_spec import (
    fields as fields,
)
from board_spec import (
    following_board as following_board,
)
from board_spec import (
    link as link,
)
from board_spec import (
    read as read,
)
from board_spec import (
    rows as rows,
)
from board_spec import (
    short_topic as short_topic,
)
from board_spec import (
    specification as specification,
)
from board_spec import (
    topic_link as topic_link,
)
from board_spec import (
    vote_deadline as vote_deadline,
)
from control import (
    Control,
    Rejected,
    board_heads,
    exact,
    ident,
    load,
    require,
    store,
    text,
)


class Governance:
    def __init__(self, control: Control, layout: dict[str, Any]) -> None:
        self.control = control
        self.layout = layout
        self.zone = ZoneInfo(layout["timezone"])
        self.heads = board_heads(control.policy)
        self.conveners = conveners(control.policy)

    @property
    def policy(self) -> dict[str, Any]:
        return self.control.policy

    @property
    def runner(self) -> Any:
        return self.layout["runner_actor"]

    @property
    def approvals_required(self) -> int:
        return len(self.heads) // 2 + 1

    def ingest(self, message: Any) -> Any:
        """The caller fetches the message from Zulip. No client supplies a sender or a ballot body."""
        require(
            not message.get("last_edit_timestamp"),
            "submit an original, unedited message",
        )
        author = self.layout["accounts"].get(str(message["sender_id"]))
        content = message["content"].strip()
        header = ad_hoc.header_of(content)
        is_meeting_request = header in ad_hoc.HEADERS
        require(
            author in self.conveners
            or (
                header == "Board minutes"
                and author
                and message["sender_id"] == self.layout.get("meeting_secretary_id")
            ),
            "sender has no board role",
        )
        msg_id = int(message["id"])
        now = datetime.fromtimestamp(message["timestamp"], UTC)
        with closing(self.control.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            key = str(msg_id)
            prior = read(db, "board-inbox", key)
            if prior:
                return prior
            if is_meeting_request:
                require(message["type"] == "stream", "use the board channel")
                result = ad_hoc.meeting(db, self, author, message, now)
            elif message["type"] == "private":
                require(
                    {row["id"] for row in message["display_recipient"]}
                    == {message["sender_id"], self.layout["secretary_id"]},
                    "use a direct message to Board Secretary",
                )
                if content.startswith("Expert session\n"):
                    result = self.expert(db, author, content, msg_id)
                else:
                    result = self.close_expert(db, author, content, msg_id)
            elif content in BALLOTS:
                result = self.ballot(db, author, message, BALLOTS[content], now)
            else:
                require(
                    message["stream_id"] == self.layout["channel"],
                    "request is outside the board channel",
                )
                header = content.splitlines()[0] if content else ""
                require(header in HEADERS, "unknown board request")
                if header == "Agenda proposal":
                    require(
                        message["subject"] == "Agenda inbox",
                        "propose agenda items in Agenda inbox",
                    )
                    result = self.proposal(db, author, content, msg_id, now)
                elif header == "Amend motion":
                    result = self.amend(db, author, message, now)
                elif header == "Chair decision":
                    result = self.chair_decision(db, author, message)
                else:
                    raise Rejected("send expert requests privately to Board Secretary")
            store(db, "board-inbox", key, result)
            return result

    def proposal(
        self,
        db: sqlite3.Connection,
        author: str,
        content: str,
        msg_id: int,
        now: datetime,
    ) -> Any:
        data = fields(
            content,
            "Agenda proposal",
            PROPOSAL_FIELDS,
            ("Title", "Question", "Why now", "Evidence"),
        )
        item_id = f"item-{msg_id}"
        item = {
            "id": item_id,
            "submitted_by": author,
            "message": msg_id,
            "submitted_at": now.isoformat(),
            "title": text(data["Title"], 100),
            "question": text(data["Question"], 420),
            "why": text(data["Why now"], 420),
            "evidence": text(data["Evidence"], 500),
            "source": link(data["Source"], self.layout["web_url"])
            if data.get("Source")
            else "",
            "state": "queued",
            **specification(data, self.policy, author),
        }
        require(
            item["kind"] != "decision"
            or (data.get("Motion") and data.get("Alternatives")),
            "decision items need a concrete motion and alternatives",
        )
        store(db, "board-item", item_id, item)
        return {"id": item_id, "title": item["title"], "state": item["state"]}

    def expert(
        self, db: sqlite3.Connection, author: str, content: str, msg_id: int
    ) -> Any:
        data = fields(
            content,
            "Expert session",
            {"Title", "Question", "Context", "Invite", "Evidence"},
            ("Title", "Question", "Context", "Invite"),
        )
        invitees = {ident(value.strip()) for value in data["Invite"].split(",")}
        allowed = self.conveners | set(self.layout.get("expert_participants", []))
        require(
            invitees
            and invitees <= allowed
            and all(seat in self.layout["accounts"].values() for seat in invitees),
            "unknown or unavailable expert participant",
        )
        session = {
            "id": f"expert-{msg_id}",
            "title": text(data["Title"], 95),
            "question": text(data["Question"], 400),
            "context": text(data["Context"], 500),
            "participants": sorted(invitees | {author, "chair"}),
            "convener": author,
            "state": "requested",
            "message": msg_id,
            "source": link(data["Evidence"], self.layout["web_url"])
            if data.get("Evidence")
            else "",
        }
        store(db, "board-expert", session["id"], session)
        return {
            "id": session["id"],
            "title": session["title"],
            "state": session["state"],
        }

    def close_expert(
        self, db: sqlite3.Connection, author: str, content: str, msg_id: int
    ) -> Any:
        data = fields(
            content,
            "Close expert session",
            {"Session", "Outcome"},
            ("Session", "Outcome"),
        )
        session = load(db, "board-expert", ident(data["Session"]))
        require(
            author in {session["convener"], "chair"} and session["state"] == "open",
            "only the convener or chair can close an open expert session",
        )
        session.update(
            state="closed", outcome=text(data["Outcome"], 400), closing_message=msg_id
        )
        store(db, "board-expert", session["id"], session)
        return {"id": session["id"], "state": "closed", "title": session["title"]}

    def prepare(
        self, db: sqlite3.Connection, actor: Any, body: Any, now: datetime
    ) -> Any:
        require(actor == self.runner, "trusted meeting runner required")
        exact(body, "week selection")
        week = body["week"]
        cutoff, preparation, _ = calendar(week, self.zone)
        require(now >= preparation, "agenda preparation window has not opened")
        old = read(db, "board-session", week)
        if old:
            return old
        eligible = {
            item["id"]: item
            for item in rows(db, "board-item")
            if item["state"] == "queued"
            and datetime.fromisoformat(item["submitted_at"]) <= cutoff
        }
        selection = body["selection"]
        require(isinstance(selection, list), "agenda selection must be a list")
        return self.schedule(db, week, eligible, selection)

    def schedule(
        self,
        db: sqlite3.Connection,
        week: str,
        eligible: Any,
        selection: Any,
        *,
        special: Any = False,
    ) -> Any:
        selected: list[dict[str, Any]] = []
        for entry in selection:
            exact(entry, "id reason")
            item_id = ident(entry["id"])
            require(
                item_id in eligible
                and not any(item["id"] == item_id for item in selected),
                "ineligible agenda item",
            )
            selected.append({"id": item_id, "reason": text(entry["reason"], 200)})
        label = "Extra board" if special else "Weekly board"
        session = {
            "id": week,
            "topic": f"{label} | {week}",
            "state": "prepared",
            "agenda": selected,
        }
        for entry in selected:
            item = eligible[entry["id"]]
            item.pop("motion_id", None)
            item.pop("discussion_outcome", None)
            label = "Extra board" if special else week
            item.update(
                week=week,
                state="scheduled",
                topic=short_topic(f"{label} | {item['message']} | ", item["title"]),
            )
            entry["topic"] = item["topic"]
            store(db, "board-item", item["id"], item)
        store(db, "board-session", week, session)
        return session

    def extra(self, db: sqlite3.Connection, actor: Any, body: Any, _now: Any) -> Any:
        require(actor == "chair", "chair authority required to convene an extra board")
        exact(body, "id selection")
        key = f"extra-{ident(body['id'])}"
        require(
            len(f"Extra board | {key}") <= ZULIP_TOPIC_LIMIT,
            "extra board name is too long",
        )
        previous = read(db, "board-session", key)
        if previous:
            return previous
        require(isinstance(body["selection"], list), "agenda selection must be a list")
        eligible = {
            item["id"]: item
            for item in rows(db, "board-item")
            if item["state"] == "queued"
        }
        return self.schedule(db, key, eligible, body["selection"], special=True)

    def begin(
        self, db: sqlite3.Connection, actor: Any, body: Any, now: datetime
    ) -> Any:
        require(actor == self.runner, "trusted meeting runner required")
        exact(body, "week")
        session = load(db, "board-session", body["week"])
        require(
            session["id"].startswith("extra-")
            or now >= calendar(body["week"], self.zone)[2],
            "the meeting window has not opened",
        )
        if session["state"] == "prepared":
            session["state"] = "open" if session["agenda"] else "closed"
            store(db, "board-session", session["id"], session)
        return session

    def motion(
        self, db: sqlite3.Connection, actor: Any, body: Any, now: datetime
    ) -> Any:
        return board_voting.motion(self, db, actor, body, now)

    def open_motion(
        self, db: sqlite3.Connection, item: Any, now: datetime, revision: Any
    ) -> Any:
        return board_voting.open_motion(self, db, item, now, revision)

    def amend(
        self, db: sqlite3.Connection, author: str, message: Any, now: datetime
    ) -> Any:
        return board_voting.amend(self, db, author, message, now)

    def ballot(
        self,
        db: sqlite3.Connection,
        author: str,
        message: Any,
        vote: Any,
        now: datetime,
    ) -> Any:
        return board_voting.ballot(self, db, message, (author, vote), now)

    def chair_decision(self, db: sqlite3.Connection, author: str, message: Any) -> Any:
        return board_voting.chair_decision(db, author, message)

    def tally(self, now: datetime) -> Any:
        return board_voting.tally(self, now)

    def finish_session(self, db: sqlite3.Connection, week: str) -> Any:
        return board_voting.finish_session(db, week)

    def snapshot(self) -> Any:
        with closing(self.control.connect()) as db:
            return {
                k: rows(db, f"board-{k}")
                for k in ("session", "item", "motion", "action", "expert")
            }

    def submit(self, actor: Any, request: dict[str, Any]) -> Any:
        exact(request, "action request_id body")
        ident(request["request_id"])
        handlers = {
            "board-prepare": self.prepare,
            "board-extra": self.extra,
            "board-begin": self.begin,
            "board-motion": self.motion,
        }
        operation = handlers.get(request["action"])
        if operation is None:
            raise Rejected("unknown board action")
        with closing(self.control.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return operation(db, actor, request["body"], datetime.now(UTC))
