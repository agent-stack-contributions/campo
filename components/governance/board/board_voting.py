"""Board motion, amendment, ballot, and tally transitions."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime
from typing import TYPE_CHECKING, Any

from board_spec import (
    fields,
    link,
    read,
    rows,
    short_topic,
    specification,
    topic_link,
    vote_deadline,
)
from control_store import (
    Rejected,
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

if TYPE_CHECKING:
    from board_governance import Governance


def motion(
    gov: Governance, db: sqlite3.Connection, actor: Any, body: Any, now: datetime
) -> Any:
    require(actor == gov.runner, "trusted meeting runner required")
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
        finish_session(db, item["week"])
        return item
    revisions = [
        row["revision"] for row in rows(db, "board-motion") if row["item"] == item["id"]
    ]
    return open_motion(gov, db, item, now, max(revisions, default=0) + 1)


def open_motion(
    gov: Governance, db: sqlite3.Connection, item: Any, now: datetime, revision: Any
) -> Any:
    motion_record = {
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
        "deadline": vote_deadline(now, gov.zone),
        "state": "voting",
    }
    new(db, "board-motion", motion_record["id"])
    store(db, "board-motion", motion_record["id"], motion_record)
    item["motion_id"] = motion_record["id"]
    store(db, "board-item", item["id"], item)
    return motion_record


def amend(
    gov: Governance, db: sqlite3.Connection, author: str, message: Any, now: datetime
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
    item.update(specification(values, gov.policy, author))
    if "Evidence" in data:
        item["evidence"] = text(data["Evidence"], 500)
    if "Source" in data:
        item["source"] = link(data["Source"], gov.layout["web_url"])
    old.update(state="superseded", amendment_reason=text(data["Reason"], 300))
    store(db, "board-motion", old["id"], old)
    return open_motion(gov, db, item, now, old["revision"] + 1)


def ballot(
    gov: Governance,
    db: sqlite3.Connection,
    message: Any,
    choice: tuple[str, Any],
    now: datetime,
) -> Any:
    author, vote = choice
    require(
        author in gov.heads and message["stream_id"] == gov.layout["channel"],
        "standing board seat required",
    )
    motion_record = next(
        (
            row
            for row in rows(db, "board-motion")
            if row["vote_topic"] == message["subject"]
        ),
        None,
    )
    if motion_record is None:
        raise Rejected("motion revision is not open for this ballot")
    require(
        motion_record["state"] == "voting"
        and datetime.fromisoformat(motion_record["opened"])
        <= now
        <= datetime.fromisoformat(motion_record["deadline"]),
        "motion revision is not open for this ballot",
    )
    require(
        (read(db, "board-publication", f"{motion_record['id']}:voting") or float("inf"))
        < message["id"],
        "the motion has not been published for voting",
    )
    key = f"{motion_record['id']}:{author}"
    last = read(db, "board-ballot", key)
    value = {
        "motion": motion_record["id"],
        "seat": author,
        "vote": vote,
        "message": int(message["id"]),
    }
    if not last or value["message"] > last["message"]:
        store(db, "board-ballot", key, value)
    return value


def chair_decision(db: sqlite3.Connection, author: str, message: Any) -> Any:
    require(author == "chair", "only the chair can decide a reserved motion")
    data = fields(
        message["content"],
        "Chair decision",
        {"Decision", "Reason"},
        ("Decision", "Reason"),
    )
    motion_record = next(
        (
            row
            for row in rows(db, "board-motion")
            if row["vote_topic"] == message["subject"]
        ),
        None,
    )
    if motion_record is None:
        raise Rejected("this motion is not awaiting a chair decision")
    require(
        motion_record["state"] == "owner decision",
        "this motion is not awaiting a chair decision",
    )
    require(
        data["Decision"] in {"approve", "decline"},
        "chair decision must be approve or decline",
    )
    motion_record.update(
        state=f"owner {data['Decision']}d",
        owner_reason=text(data["Reason"], 400),
        owner_message=message["id"],
    )
    store(db, "board-motion", motion_record["id"], motion_record)
    return motion_record


def tally(gov: Governance, now: datetime) -> Any:
    with closing(gov.control.connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for motion_record in rows(db, "board-motion"):
            if motion_record["state"] != "voting":
                continue
            ballots = [
                row
                for row in rows(db, "board-ballot")
                if row["motion"] == motion_record["id"]
            ]
            if len(ballots) < len(gov.heads) and now < datetime.fromisoformat(
                motion_record["deadline"]
            ):
                continue
            yes = sum(row["vote"] == "yes" for row in ballots)
            no = sum(row["vote"] == "no" for row in ballots)
            status = "declined" if no >= gov.approvals_required else "deferred"
            if yes >= gov.approvals_required:
                status = (
                    "owner decision"
                    if motion_record["route"] == "reserved"
                    else "approved"
                )
            motion_record.update(
                state=status, ballots=ballots, closed_at=now.isoformat()
            )
            store(db, "board-motion", motion_record["id"], motion_record)
            item = load(db, "board-item", motion_record["item"])
            item["state"] = (
                "queued" if status == "deferred" and not item.get("ad_hoc") else status
            )
            store(db, "board-item", item["id"], item)
            if status == "approved" and motion_record["route"] != "none":
                action = {
                    "id": motion_record["id"],
                    "owner": motion_record["owner"],
                    "route": motion_record["route"],
                    "arguments": motion_record["arguments"],
                    "state": "approved",
                    "affected": motion_record["affected"],
                    "topic": topic_link(
                        gov.layout["web_url"],
                        gov.layout["channel"],
                        motion_record["vote_topic"],
                    ),
                }
                store(db, "board-action", action["id"], action)
                output(
                    db,
                    f"commitment-board-{motion_record['id']}",
                    motion_record["title"],
                    "\n".join(
                        [
                            motion_record["motion"],
                            f"Accountable owner: {gov.policy['actors'][motion_record['owner']]['name']}",
                            f"Review point: {motion_record['review']}",
                            f"Completion check: {motion_record['success']}",
                            f"Zulip discussion and vote: {action['topic']}",
                        ]
                    ),
                )
            finish_session(db, item["week"])


def finish_session(db: sqlite3.Connection, week: str) -> Any:
    session = load(db, "board-session", week)
    if session.get("ad_hoc"):
        return
    if all(
        load(db, "board-item", entry["id"])["state"] != "scheduled"
        for entry in session["agenda"]
    ):
        session["state"] = "closed"
        store(db, "board-session", week, session)
