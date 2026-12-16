"""Agenda constants, Zulip link helpers, and motion specification validation."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, time, timedelta
from typing import Any
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import ad_hoc
from control_store import (
    board_heads,
    exact,
    ident,
    require,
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
