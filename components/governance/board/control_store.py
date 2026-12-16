"""Low-level SQLite record storage and validation primitives for board control."""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from typing import Any

ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
SHA = re.compile(r"[a-f0-9]{64}\Z")
MAX_FRAME = 16384
LEASE_SECONDS = 300
SENSITIVE = re.compile(
    r"-----BEGIN |sk-(?:proj-)?[A-Za-z0-9_-]{14,}|gh[pousr]_[A-Za-z0-9_]{10,}|"
    r"Bearer\s+\S+|(?:/Users/|/home/|/volume\d/|/srv/)[^\s]+|"
    r"(?:\d{1,3}\.){3}\d{1,3}|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|"
    r"https?://|[\x00-\x08\x0b-\x1f]",
    re.IGNORECASE,
)


def board_heads(policy: dict[str, Any]) -> set[str]:
    return {
        name
        for name, actor in policy["actors"].items()
        if actor["kind"] in {"head", "architecture"}
    }


class Rejected(ValueError):
    pass


def require(condition: Any, reason: Any) -> None:
    if not condition:
        raise Rejected(reason)


def iso() -> Any:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def canon(value: Any) -> Any:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def ident(value: Any) -> Any:
    require(isinstance(value, str) and ID.fullmatch(value), "invalid identifier")
    return value


def text(value: Any, limit: int = 500) -> Any:
    require(
        isinstance(value, str) and 0 < len(value.strip()) <= limit,
        "invalid shared text length",
    )
    require(not SENSITIVE.search(value), "shared text contains restricted data")
    return value.strip()


def digest(value: Any) -> Any:
    require(
        isinstance(value, str) and SHA.fullmatch(value),
        "receipt must be a SHA-256 digest",
    )
    return value


def exact(value: Any, keys: Any) -> None:
    require(
        isinstance(value, dict) and set(value) == set(keys.split()),
        "unexpected request fields",
    )


def event(
    db: sqlite3.Connection, actor: Any, verb: Any, target: Any, payload: Any
) -> None:
    db.execute(
        "INSERT INTO audit VALUES(NULL,?,?,?,?,?)",
        (iso(), actor, verb, target, canon(payload)),
    )


def store(db: sqlite3.Connection, kind: str, key: str, value: Any) -> None:
    db.execute(
        "INSERT INTO records(kind,id,body) VALUES(?,?,?) "
        "ON CONFLICT(kind,id) DO UPDATE SET body=excluded.body",
        (kind, key, canon(value)),
    )


def load(db: sqlite3.Connection, kind: str, key: str) -> Any:
    row = db.execute(
        "SELECT body FROM records WHERE kind=? AND id=?", (kind, key)
    ).fetchone()
    require(row is not None, f"{kind} is unknown")
    return json.loads(row[0])


def entries(db: sqlite3.Connection, kind: str) -> Any:
    return [
        json.loads(row[0])
        for row in db.execute(
            "SELECT body FROM records WHERE kind=? ORDER BY id",
            (kind,),
        )
    ]


def new(db: sqlite3.Connection, kind: str, key: str) -> Any:
    require(
        db.execute(
            "SELECT 1 FROM records WHERE kind=? AND id=?", (kind, key)
        ).fetchone()
        is None,
        f"{kind} already exists",
    )


def output(db: sqlite3.Connection, key: str, title: str, description: Any) -> Any:
    db.execute(
        "INSERT INTO outbox(id,title,description) VALUES(?,?,?)",
        (key, title, description),
    )


def owns(actor: Any, dept: Any) -> Any:
    require(
        actor["kind"] == "head" and actor["department"] == dept,
        "department authority required",
    )


def held(db: sqlite3.Connection, target: Any) -> Any:
    row = db.execute(
        "SELECT body FROM records WHERE kind='hold' AND id=?", (target,)
    ).fetchone()
    return row is not None and json.loads(row[0])["status"] == "held"


def department_open(db: sqlite3.Connection, department: Any) -> Any:
    return not any(
        item["department"] == department and item["status"] == "paused"
        for item in entries(db, "department")
    )
