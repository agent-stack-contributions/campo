"""Durable agenda, ballots and expert sessions for the private Zulip board."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import ad_hoc
from control import (
    Control,
    Rejected,
    board_heads,
    canon,
    exact,
    ident,
    load,
    new,
    output,
    require,
    store,
    text,
)

BALLOTS = {"Vote approve": "yes", "Vote decline": "no", "Vote abstain": "abstain"}
HEADERS = {
    "Agenda proposal",
    "Expert session",
    "Amend motion",
    "Close expert session",
    "Chair decision",
} | ad_hoc.HEADERS
ACTIONS = {"none", "reserved", "tool-promote", "delegate", "resolve-expert-topic"}
ITEM_TYPES = {"decision", "discussion", "information"}
ZULIP_TOPIC_LIMIT = 60
# Both meeting types publish the same Zulip ballot. Keep the motion and
# alternative short enough to read with the voting instructions and mentions.
# Before raising these limits, test ballot publication and amendment with both
# fields full and all heads mentioned.
MOTION_LIMIT = 460
ALTERNATIVE_LIMIT = 400


def calendar(week: str, zone: ZoneInfo) -> Any:
    day = date.fromisoformat(week)
    require(day.weekday() == 0, "the ordinary board date must be a Monday")
    session = datetime.combine(day, time(9), zone)
    cutoff = datetime.combine(day - timedelta(days=4), time(17), zone)
    return cutoff, session - timedelta(days=3), session


def following_board(now: datetime, zone: ZoneInfo) -> Any:
    day = now.astimezone(zone).date()
    monday = day + timedelta(days=(-day.weekday()) % 7)
    if now >= datetime.combine(monday, time(9), zone):
        monday += timedelta(days=7)
    return monday.isoformat()


def vote_deadline(now: datetime, zone: ZoneInfo) -> Any:
    local = now.astimezone(zone)
    candidate = local.date() + timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate += timedelta(days=1)
    return datetime.combine(candidate, time(9), zone).isoformat()


def read(db: sqlite3.Connection, kind: str, key: str) -> Any:
    row = db.execute(
        "SELECT body FROM records WHERE kind=? AND id=?", (kind, key)
    ).fetchone()
    return json.loads(row[0]) if row else None


def rows(db: sqlite3.Connection, kind: str) -> Any:
    return [
        json.loads(row[0])
        for row in db.execute(
            "SELECT body FROM records WHERE kind=? ORDER BY rowid", (kind,)
        )
    ]


def fields(content: str, header: Any, allowed: Any, required: Any) -> Any:
    lines = [row.strip() for row in content.splitlines() if row.strip()]
    require(lines and lines[0] == header, "unknown board request")
    result = {}
    for line in lines[1:]:
        key, separator, value = line.partition(":")
        require(
            separator and key in allowed and key not in result,
            "unknown or repeated board field",
        )
        result[key] = value.strip()
    require(set(required) <= result.keys(), "missing required board field")
    return result


def link(value: Any, zulip_url: Any) -> Any:
    parsed = urlsplit(value)
    origin = urlsplit(zulip_url)
    require(
        (parsed.scheme, parsed.netloc) == (origin.scheme, origin.netloc)
        and parsed.path == "/"
        and not parsed.query
        and not any(c.isspace() for c in value)
        and re.fullmatch(
            r"narrow/channel/[\w.%/-]+/(?:near|with)/[1-9][0-9]*", parsed.fragment
        ),
        "evidence must be a link to a message in this Zulip organization",
    )
    return value


def topic_link(origin: Any, channel: int, topic: Any, message: Any = None) -> Any:
    encoded = quote(topic, safe="").replace(".", ".2E").replace("%", ".")
    return f"{origin}/#narrow/channel/{channel}/topic/{encoded}" + (
        f"/near/{message}" if message else ""
    )


def short_topic(prefix: str, title: str) -> Any:
    return (prefix + title)[:ZULIP_TOPIC_LIMIT].rstrip()


def conveners(policy: dict[str, Any]) -> set[str]:
    return board_heads(policy) | {
        name
        for name, seat in policy["actors"].items()
        if seat["kind"] in {"chair", "chief"}
    }


def specification(
    values: Any, policy: dict[str, Any], author: str, *, existing_owner: Any = None
) -> Any:
    owner = ident(values.get("Owner", existing_owner or author))
    require(owner in conveners(policy), "invalid accountable owner")
    kind = values.get("Kind", "decision")
    require(kind in ITEM_TYPES, "kind must be decision, discussion or information")
    route = values.get("Action", "none" if kind != "decision" else "reserved")
    require(
        route in ACTIONS and (kind == "decision" or route == "none"),
        "unknown action for this item",
    )
    require(
        route in {"none", "reserved"} or owner == author,
        "the accountable owner must submit or amend an executable motion",
    )
    arguments = json.loads(values.get("Arguments", "{}"))
    require(isinstance(arguments, dict), "action arguments must be a JSON object")
    if route in {"none", "reserved"}:
        exact(arguments, "")
    elif route == "resolve-expert-topic":
        exact(arguments, "session")
        ident(arguments["session"])
    elif route == "tool-promote":
        exact(arguments, "id artifact")
        ident(arguments["id"])
        require(
            bool(re.fullmatch(r"[a-f0-9]{64}", arguments["artifact"])),
            "exact artifact required",
        )
    else:
        exact(arguments, "id objective role instruction")
        for key in ("id", "objective", "role"):
            ident(arguments[key])
        arguments["instruction"] = text(arguments["instruction"])
    affected = [
        ident(value.strip())
        for value in values.get("Affected", "").split(",")
        if value.strip()
    ]
    require(
        len(set(affected)) == len(affected)
        and set(affected) <= policy["department_hosts"].keys(),
        "use named departments in Affected",
    )
    require(
        route in {"none", "reserved"}
        or (values.get("Motion") and values.get("Review") and values.get("Success")),
        "an executable motion needs a motion, review point and completion check",
    )
    return {
        "kind": kind,
        "owner": owner,
        "affected": affected,
        "route": route,
        "arguments": arguments,
        "motion": text(values.get("Motion") or values["Question"], MOTION_LIMIT),
        "alternatives": text(values["Alternatives"], ALTERNATIVE_LIMIT)
        if values.get("Alternatives")
        else "",
        "review": text(values["Review"], 120) if values.get("Review") else "",
        "success": text(values["Success"], 240) if values.get("Success") else "",
    }


PROPOSAL_FIELDS = {
    "Title",
    "Question",
    "Why now",
    "Evidence",
    "Source",
    "Kind",
    "Owner",
    "Affected",
    "Motion",
    "Alternatives",
    "Action",
    "Arguments",
    "Review",
    "Success",
}


class Governance:
    def __init__(self, control: Control, layout: dict[str, Any]) -> None:
        self.control = control
        self.policy = control.policy
        self.layout = layout
        self.zone = ZoneInfo(layout["timezone"])
        self.heads = board_heads(self.policy)
        self.conveners = conveners(self.policy)
        self.runner = layout["runner_actor"]
        self.approvals_required = len(self.heads) // 2 + 1

    def ingest(self, message: Any) -> Any:
        """The caller fetches the message from Zulip. No client supplies a sender or a ballot body."""
        require(
            not message.get("last_edit_timestamp"),
            "submit an original, unedited message",
        )
        author = self.layout["accounts"].get(str(message["sender_id"]))
        content = message["content"].strip()
        header = content.partition("\n")[0]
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
        require(actor == self.runner, "trusted meeting runner required")
        exact(body, "id result")
        item = load(db, "board-item", ident(body["id"]))
        if item.get("motion_id"):
            return load(db, "board-motion", item["motion_id"])
        if item.get("discussion_outcome"):
            return item
        require(item["state"] == "scheduled", "scheduled agenda item required")
        session = load(db, "board-session", item["week"])
        require(session["state"] == "open", "meeting is not open")
        require(
            body["result"] in {"vote", "discussed", "deferred"}, "invalid agenda result"
        )
        if item["kind"] != "decision" or body["result"] != "vote":
            item["discussion_outcome"] = body["result"]
            item["state"] = "discussed" if body["result"] == "discussed" else "queued"
            store(db, "board-item", item["id"], item)
            self.finish_session(db, item["week"])
            return item
        revisions = [
            row["revision"]
            for row in rows(db, "board-motion")
            if row["item"] == item["id"]
        ]
        return self.open_motion(db, item, now, max(revisions, default=0) + 1)

    def open_motion(
        self, db: sqlite3.Connection, item: Any, now: datetime, revision: Any
    ) -> Any:
        motion = {
            **{
                key: item[key]
                for key in (
                    "title",
                    "topic",
                    "owner",
                    "affected",
                    "motion",
                    "alternatives",
                    "route",
                    "arguments",
                    "review",
                    "success",
                )
            },
            "id": f"{item['id']}-r{revision}",
            "item": item["id"],
            "revision": revision,
            "week": item["week"],
            "vote_topic": short_topic(
                f"Vote {revision} | {item['message']} | ", item["title"]
            ),
            "opened": now.isoformat(timespec="seconds"),
            "deadline": vote_deadline(now, self.zone),
            "state": "voting",
        }
        new(db, "board-motion", motion["id"])
        store(db, "board-motion", motion["id"], motion)
        item["motion_id"] = motion["id"]
        store(db, "board-item", item["id"], item)
        return motion

    def amend(
        self, db: sqlite3.Connection, author: str, message: Any, now: datetime
    ) -> Any:
        data = fields(
            message["content"],
            "Amend motion",
            {
                "Motion",
                "Reason",
                "Action",
                "Arguments",
                "Review",
                "Success",
                "Alternatives",
                "Evidence",
                "Source",
            },
            ("Motion", "Reason"),
        )
        old = next(
            (
                row
                for row in rows(db, "board-motion")
                if row["vote_topic"] == message["subject"]
            ),
            None,
        )
        if old is None:
            raise Rejected("motion cannot be amended")
        require(
            old["state"] == "voting"
            and author in {old["owner"], "chair", "chief-of-staff"}
            and now <= datetime.fromisoformat(old["deadline"]),
            "motion cannot be amended",
        )
        require(
            (read(db, "board-publication", f"{old['id']}:voting") or float("inf"))
            < message["id"],
            "the motion has not been published for amendment",
        )
        item = load(db, "board-item", old["item"])
        if item.get("ad_hoc"):
            require(
                not {"Action", "Arguments"} & data.keys(),
                "authorize an ad hoc follow-up when you close the meeting",
            )
        values = {
            "Owner": old["owner"],
            "Affected": ",".join(old["affected"]),
            "Action": old["route"],
            "Arguments": canon(old["arguments"]),
            "Review": old["review"],
            "Success": old["success"],
            "Alternatives": old["alternatives"],
            "Question": item["question"],
            **data,
        }
        item.update(specification(values, self.policy, author))
        if "Evidence" in data:
            item["evidence"] = text(data["Evidence"], 500)
        if "Source" in data:
            item["source"] = link(data["Source"], self.layout["web_url"])
        old.update(state="superseded", amendment_reason=text(data["Reason"], 300))
        store(db, "board-motion", old["id"], old)
        return self.open_motion(db, item, now, old["revision"] + 1)

    def ballot(
        self,
        db: sqlite3.Connection,
        author: str,
        message: Any,
        vote: Any,
        now: datetime,
    ) -> Any:
        require(
            author in self.heads and message["stream_id"] == self.layout["channel"],
            "standing board seat required",
        )
        motion = next(
            (
                row
                for row in rows(db, "board-motion")
                if row["vote_topic"] == message["subject"]
            ),
            None,
        )
        if motion is None:
            raise Rejected("motion revision is not open for this ballot")
        require(
            motion["state"] == "voting"
            and datetime.fromisoformat(motion["opened"])
            <= now
            <= datetime.fromisoformat(motion["deadline"]),
            "motion revision is not open for this ballot",
        )
        require(
            (read(db, "board-publication", f"{motion['id']}:voting") or float("inf"))
            < message["id"],
            "the motion has not been published for voting",
        )
        key = f"{motion['id']}:{author}"
        last = read(db, "board-ballot", key)
        value = {
            "motion": motion["id"],
            "seat": author,
            "vote": vote,
            "message": int(message["id"]),
        }
        if not last or value["message"] > last["message"]:
            store(db, "board-ballot", key, value)
        return value

    def chair_decision(self, db: sqlite3.Connection, author: str, message: Any) -> Any:
        require(author == "chair", "only the chair can decide a reserved motion")
        data = fields(
            message["content"],
            "Chair decision",
            {"Decision", "Reason"},
            ("Decision", "Reason"),
        )
        motion = next(
            (
                row
                for row in rows(db, "board-motion")
                if row["vote_topic"] == message["subject"]
            ),
            None,
        )
        if motion is None:
            raise Rejected("this motion is not awaiting a chair decision")
        require(
            motion["state"] == "owner decision",
            "this motion is not awaiting a chair decision",
        )
        require(
            data["Decision"] in {"approve", "decline"},
            "chair decision must be approve or decline",
        )
        motion.update(
            state=f"owner {data['Decision']}d",
            owner_reason=text(data["Reason"], 400),
            owner_message=message["id"],
        )
        store(db, "board-motion", motion["id"], motion)
        return motion

    def tally(self, now: datetime) -> Any:
        with closing(self.control.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for motion in rows(db, "board-motion"):
                if motion["state"] != "voting":
                    continue
                ballots = [
                    row
                    for row in rows(db, "board-ballot")
                    if row["motion"] == motion["id"]
                ]
                if len(ballots) < len(self.heads) and now < datetime.fromisoformat(
                    motion["deadline"]
                ):
                    continue
                yes = sum(row["vote"] == "yes" for row in ballots)
                no = sum(row["vote"] == "no" for row in ballots)
                status = "declined" if no >= self.approvals_required else "deferred"
                if yes >= self.approvals_required:
                    status = (
                        "owner decision"
                        if motion["route"] == "reserved"
                        else "approved"
                    )
                motion.update(state=status, ballots=ballots, closed_at=now.isoformat())
                store(db, "board-motion", motion["id"], motion)
                item = load(db, "board-item", motion["item"])
                item["state"] = (
                    "queued"
                    if status == "deferred" and not item.get("ad_hoc")
                    else status
                )
                store(db, "board-item", item["id"], item)
                if status == "approved" and motion["route"] != "none":
                    action = {
                        "id": motion["id"],
                        "owner": motion["owner"],
                        "route": motion["route"],
                        "arguments": motion["arguments"],
                        "state": "approved",
                        "affected": motion["affected"],
                        "topic": topic_link(
                            self.layout["web_url"],
                            self.layout["channel"],
                            motion["vote_topic"],
                        ),
                    }
                    store(db, "board-action", action["id"], action)
                    output(
                        db,
                        f"commitment-board-{motion['id']}",
                        motion["title"],
                        "\n".join(
                            [
                                motion["motion"],
                                f"Accountable owner: {self.policy['actors'][motion['owner']]['name']}",
                                f"Review point: {motion['review']}",
                                f"Completion check: {motion['success']}",
                                f"Zulip discussion and vote: {action['topic']}",
                            ]
                        ),
                    )
                self.finish_session(db, item["week"])

    def finish_session(self, db: sqlite3.Connection, week: str) -> Any:
        session = load(db, "board-session", week)
        if session.get("ad_hoc"):
            return
        if all(
            load(db, "board-item", entry["id"])["state"] != "scheduled"
            for entry in session["agenda"]
        ):
            session["state"] = "closed"
            store(db, "board-session", week, session)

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
