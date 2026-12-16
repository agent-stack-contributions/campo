"""Organization authority and durable intents. The operator owns this process and policy."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from control_governance import (
    board_updates as board_updates,
)
from control_governance import (
    decision as decision,
)
from control_governance import (
    govern as govern,
)
from control_governance import (
    report as report,
)
from control_operations import (
    holds as holds,
)
from control_operations import (
    job as job,
)
from control_operations import (
    staff as staff,
)
from control_operations import (
    tools as tools,
)
from control_store import (
    ID as ID,
)
from control_store import (
    LEASE_SECONDS as LEASE_SECONDS,
)
from control_store import (
    MAX_FRAME as MAX_FRAME,
)
from control_store import (
    SENSITIVE as SENSITIVE,
)
from control_store import (
    SHA as SHA,
)
from control_store import (
    Rejected as Rejected,
)
from control_store import (
    board_heads as board_heads,
)
from control_store import (
    canon as canon,
)
from control_store import (
    department_open as department_open,
)
from control_store import (
    digest as digest,
)
from control_store import (
    entries as entries,
)
from control_store import (
    event as event,
)
from control_store import (
    exact as exact,
)
from control_store import (
    held as held,
)
from control_store import (
    ident as ident,
)
from control_store import (
    iso as iso,
)
from control_store import (
    load as load,
)
from control_store import (
    new as new,
)
from control_store import (
    output as output,
)
from control_store import (
    owns as owns,
)
from control_store import (
    require as require,
)
from control_store import (
    store as store,
)
from control_store import (
    text as text,
)


class Control:
    def __init__(self, database: str | Path, policy: str | Path) -> None:
        self.database = Path(database)
        self.policy: dict[str, Any] = json.loads(Path(policy).read_text())
        with closing(self.connect()) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS records(kind TEXT, id TEXT, body TEXT NOT NULL, PRIMARY KEY(kind,id));
                CREATE TABLE IF NOT EXISTS receipts(actor TEXT, nonce TEXT, hash TEXT, response TEXT, PRIMARY KEY(actor,nonce));
                CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY, at TEXT, actor TEXT, action TEXT, target TEXT, body TEXT);
                CREATE TABLE IF NOT EXISTS outbox(id TEXT PRIMARY KEY, title TEXT, description TEXT, delivered TEXT);
            """)

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.database, timeout=8)

    def submit(self, actor_id: str, request: dict[str, Any]) -> Any:
        actor = self.policy["actors"].get(actor_id)
        require(actor is not None, "unknown principal")
        exact(request, "action request_id body")
        action, nonce, body = (
            request["action"],
            ident(request["request_id"]),
            request["body"],
        )
        ident(action)
        require(
            isinstance(body, dict) and len(canon(request).encode()) <= MAX_FRAME,
            "invalid intent",
        )
        request_sha = hashlib.sha256(canon(request).encode()).hexdigest()
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute(
                "SELECT hash,response FROM receipts WHERE actor=? AND nonce=?",
                (actor_id, nonce),
            ).fetchone()
            if prior is not None:
                require(
                    prior[0] == request_sha,
                    "request id was used for a different intent",
                )
                return json.loads(prior[1])
            if action in {"objective", "view", "respond", "decide"}:
                value = decision(db, self.policy, actor_id, action, body)
            elif action in {
                "commitment",
                "pause-department",
                "resume-department",
                "set-priority",
            }:
                value = govern(db, self.policy, actor, action, body)
            elif action in {"staff", "configure", "pause", "resume", "retire"}:
                value = staff(db, self.policy, actor_id, action, body)
            elif action in {
                "tool",
                "tool-revise",
                "tool-tested",
                "tool-review",
                "tool-promote",
                "tool-retire",
            }:
                value = tools(db, self.policy, actor_id, action, body)
            elif action in {"hold", "clear"}:
                value = holds(db, self.policy, actor_id, action, body)
            elif action == "report":
                value = report(db, actor, actor_id, body)
            elif action in {"delegate", "reassign", "claim", "heartbeat", "complete"}:
                value = job(db, actor, actor_id, action, body)
            else:
                raise Rejected("unknown action")
            event(
                db,
                actor_id,
                action,
                value.get("id") or value.get("objective") or value["department"],
                value,
            )
            db.execute(
                "INSERT INTO receipts VALUES(?,?,?,?)",
                (actor_id, nonce, request_sha, canon(value)),
            )
            return value

    def snapshot(self, actor_id: str) -> Any:
        actor = self.policy["actors"].get(actor_id)
        require(actor is not None, "unknown principal")
        with closing(self.connect()) as db:
            if actor["kind"] in {"chair", "chief"}:
                snapshot = {
                    kind: entries(db, kind)
                    for kind in (
                        "objective",
                        "view",
                        "response",
                        "decision",
                        "commitment",
                        "department",
                        "role",
                        "tool",
                        "hold",
                        "job",
                        "report",
                    )
                }
                snapshot["roster"] = {
                    seat: charter
                    for seat, charter in self.policy["actors"].items()
                    if charter["kind"] != "runner"
                }
                now = dt.datetime.now(dt.UTC)
                for item in snapshot["job"]:
                    if (
                        item.get("outcome") == "verified"
                        and item["harness"] == "hermes"
                    ):
                        item.update(
                            outcome="executed",
                            evidence_note="Legacy job receipt records process execution only.",
                        )
                    if (
                        item["status"] == "running"
                        and dt.datetime.fromisoformat(item["lease_until"]) <= now
                    ):
                        item.update(
                            status="coverage-warning",
                            blocked_reason="execution lease expired",
                        )
                return snapshot
            role_scope = "host" if actor["kind"] == "runner" else "department"

            def scope(kind: str) -> Any:
                return [
                    row
                    for row in entries(db, kind)
                    if row.get(role_scope) == actor[role_scope]
                ]

            if actor["kind"] == "runner":
                ranks = {"urgent": 0, "high": 1, "normal": 2, "low": 3}
                objectives = {
                    item["id"]: ranks[item.get("priority", "normal")]
                    for item in entries(db, "objective")
                }
                return {
                    "role": scope("role"),
                    "job": sorted(
                        scope("job"), key=lambda job: objectives[job["objective"]]
                    ),
                }
            visible = {
                "objective": entries(db, "objective"),
                "decision": entries(db, "decision"),
                "commitment": entries(db, "commitment"),
                "department": scope("department"),
                "view": entries(db, "view"),
                "response": entries(db, "response"),
                "role": scope("role"),
                "tool": scope("tool"),
                "job": scope("job"),
            }
            if actor_id in self.policy["tool_reviewers"]:
                visible.update(tool=entries(db, "tool"), hold=entries(db, "hold"))
            else:
                visible["hold"] = [
                    hold
                    for hold in entries(db, "hold")
                    if any(tool["id"] == hold["id"] for tool in visible["tool"])
                ]
            if actor_id in self.policy["board_update_readers"]:
                visible["board_updates"] = board_updates(
                    db, visible["objective"], self.policy
                )
            return visible
