"""Strategic decisions, commitments, reports, and board updates."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any

from control_store import (
    Rejected,
    board_heads,
    canon,
    digest,
    entries,
    exact,
    ident,
    iso,
    load,
    new,
    output,
    require,
    store,
    text,
)


def govern(
    db: sqlite3.Connection, policy: dict[str, Any], actor: Any, action: Any, body: Any
) -> Any:
    if action == "set-priority":
        exact(body, "objective priority reason")
        require(actor["kind"] == "chair", "chair controls strategic priority")
        objective = load(db, "objective", ident(body["objective"]))
        require(
            body["priority"] in {"urgent", "high", "normal", "low"}, "unknown priority"
        )
        objective.update(
            priority=body["priority"], priority_reason=text(body["reason"], 200)
        )
        store(db, "objective", objective["id"], objective)
        return objective

    if action in {"pause-department", "resume-department"}:
        exact(body, "department reason")
        require(actor["kind"] == "chair", "chair controls department availability")
        department = ident(body["department"])
        require(department in policy["department_hosts"], "unknown department")
        state = "paused" if action == "pause-department" else "active"
        value = {
            "department": department,
            "status": state,
            "reason": text(body["reason"], 200),
        }
        if state == "paused":
            for item in entries(db, "job"):
                if item["department"] == department and item["status"] in {
                    "running",
                    "queued",
                }:
                    item.update(status="revoked", blocked_reason="department paused")
                    store(db, "job", item["id"], item)
        store(db, "department", department, value)
        return value

    exact(body, "objective department outcome measure")
    require(actor["kind"] in {"chief", "chair"}, "chief of staff or chair required")
    objective = ident(body["objective"])
    load(db, "decision", objective)
    department = ident(body["department"])
    require(department in policy["department_hosts"], "unknown department")
    manager = next(
        name
        for name, seat in policy["actors"].items()
        if seat["kind"] == "head" and seat["department"] == department
    )
    key = f"{objective}:{department}"
    new(db, "commitment", key)
    value = {
        "id": key,
        "objective": objective,
        "department": department,
        "accountable": manager,
        "outcome": text(body["outcome"]),
        "measure": text(body["measure"], 180),
    }
    store(db, "commitment", key, value)
    output(
        db,
        f"commitment-{key}",
        f"Commitment for {manager}",
        json.dumps(value, indent=2),
    )
    return value


def decision(
    db: sqlite3.Connection,
    policy: dict[str, Any],
    actor_id: str,
    action: str,
    body: Any,
) -> Any:
    actor = policy["actors"][actor_id]
    if action == "objective":
        exact(body, "id title outcome department")
        require(actor["kind"] == "chair", "chair records strategy")
        key = ident(body["id"])
        new(db, "objective", key)
        value = {
            "id": key,
            "title": text(body["title"], 100),
            "outcome": text(body["outcome"]),
            "department": ident(body["department"]),
            "status": "active",
            "priority": "normal",
        }
        require(
            value["department"] in policy["department_hosts"],
            "unknown department",
        )
        store(db, "objective", key, value)
        output(db, f"objective-{key}", value["title"], value["outcome"])
        return value

    key = ident(body.get("objective"))
    objective = load(db, "objective", key)
    if action == "view":
        exact(body, "objective observation recommendation")
        require(actor_id in board_heads(policy), "board head required")
        value = {
            "objective": key,
            "actor": actor_id,
            "observation": text(body["observation"]),
            "recommendation": text(body["recommendation"]),
            "published_at": iso(),
        }
        store(db, "view", f"{key}:{actor_id}", value)
        return value
    if action == "respond":
        exact(body, "objective peer view_sha256 response")
        require(actor_id in board_heads(policy), "board head required")
        peer = ident(body["peer"])
        require(
            peer in board_heads(policy) and peer != actor_id,
            "response must address another board head",
        )
        view = load(db, "view", f"{key}:{peer}")
        view_sha = hashlib.sha256(canon(view).encode()).hexdigest()
        require(digest(body["view_sha256"]) == view_sha, "peer view changed")
        value = {
            "objective": key,
            "actor": actor_id,
            "peer": peer,
            "view_sha256": view_sha,
            "response": text(body["response"]),
            "published_at": iso(),
        }
        response_id = f"{key}:{actor_id}:{peer}:{view_sha}"
        new(db, "response", response_id)
        store(db, "response", response_id, value)
        return value

    exact(body, "objective decision rationale dissent")
    require(actor["kind"] == "chair", "chair records the decision")
    new(db, "decision", key)
    views = [v for v in entries(db, "view") if v["objective"] == key]
    require(
        len({v["actor"] for v in views}) >= 2,
        "record distinct departmental perspectives first",
    )
    value = {
        "objective": key,
        "decision": text(body["decision"]),
        "rationale": text(body["rationale"]),
        "dissent": text(body["dissent"]),
        "department": objective["department"],
        "views": views,
    }
    store(db, "decision", key, value)
    output(
        db,
        f"decision-{key}",
        f"Decision on {objective['title']}",
        json.dumps(value, indent=2),
    )
    return value


def report(db: sqlite3.Connection, actor: Any, actor_id: str, body: Any) -> Any:
    exact(body, "id objective outcome receipt_sha256")
    require(actor["kind"] in {"head", "architecture"}, "head required")
    key = ident(body["id"])
    objective = ident(body["objective"])
    load(db, "decision", objective)
    new(db, "report", key)
    value = {
        "id": key,
        "objective": objective,
        "actor": actor_id,
        "outcome": text(body["outcome"]),
        "receipt_sha256": digest(body["receipt_sha256"]),
        "published_at": iso(),
    }
    store(db, "report", key, value)
    return value


def board_updates(
    db: sqlite3.Connection, objectives: Any, policy: dict[str, Any]
) -> Any:
    """Project the latest board-published view and outcome per seat and active objective."""
    active = {row["id"] for row in objectives if row["status"] == "active"}
    latest = {}
    for at, kind, body in db.execute(
        "SELECT at,action,body FROM audit WHERE action IN ('view','report') ORDER BY seq DESC"
    ):
        row = json.loads(body)
        key = (row["actor"], row["objective"], kind)
        if (
            row["actor"] not in board_heads(policy)
            or row["objective"] not in active
            or key in latest
        ):
            continue
        fields = ("observation", "recommendation") if kind == "view" else ("outcome",)
        try:
            # Report text can legitimately cite revisions. Keep them behind the evidence record.
            summary = {
                field: re.sub(
                    r"\b[0-9a-f]{40,64}\b", "the recorded revision", text(row[field])
                )
                for field in fields
            }
        except (KeyError, Rejected):
            continue
        latest[key] = {
            "actor": row["actor"],
            "objective": row["objective"],
            "published_at": at,
            **summary,
        }
    return list(latest.values())
