"""Department staffing, tools, holds, and job delegation handlers."""

from __future__ import annotations

import datetime as dt
import sqlite3
from typing import Any

from control_store import (
    LEASE_SECONDS,
    department_open,
    digest,
    entries,
    exact,
    held,
    ident,
    iso,
    load,
    new,
    owns,
    require,
    store,
    text,
)


def staff(
    db: sqlite3.Connection,
    policy: dict[str, Any],
    actor_id: str,
    action: str,
    body: Any,
) -> Any:
    actor = policy["actors"][actor_id]
    key = ident(body.get("id"))
    if action == "staff":
        exact(body, "id purpose harness tracker")
        require(actor["kind"] == "head", "department head required")
        require(key not in policy["actors"], "protected office identifier")
        new(db, "role", key)
        dept = actor["department"]
        require(department_open(db, dept), "department is paused")
        harness = ident(body["harness"])
        require(
            harness in policy["department_harnesses"][dept],
            "harness adapter is not qualified here",
        )
        value = {
            "id": key,
            "department": dept,
            "manager": actor_id,
            "host": policy["department_hosts"][dept],
            "purpose": text(body["purpose"], 200),
            "harness": harness,
            "tracker": ident(body["tracker"]),
            "revision": 1,
            "status": "active",
        }
    else:
        current = load(db, "role", key)
        owns(actor, current["department"])
        require(current["status"] != "retired", "identity is retired")
        value = {**current, "revision": current["revision"] + 1}
        if action == "configure":
            exact(body, "id purpose harness tracker")
            require(department_open(db, current["department"]), "department is paused")
            harness = ident(body["harness"])
            require(
                harness in policy["department_harnesses"][current["department"]],
                "harness adapter is not qualified here",
            )
            value.update(
                purpose=text(body["purpose"], 200),
                harness=harness,
                tracker=ident(body["tracker"]),
            )
        else:
            exact(body, "id")
            value["status"] = {
                "pause": "paused",
                "resume": "active",
                "retire": "retired",
            }[action]
        for item in entries(db, "job"):
            if item["role"] == key and item["status"] in {"queued", "running"}:
                item.update(status="revoked", blocked_reason="staff revision changed")
                store(db, "job", item["id"], item)
    store(db, "role", key, value)
    return value


def tools(
    db: sqlite3.Connection,
    policy: dict[str, Any],
    actor_id: str,
    action: str,
    body: Any,
) -> Any:
    actor = policy["actors"][actor_id]
    key = ident(body.get("id"))
    if action == "tool":
        exact(body, "id purpose artifact_sha256 provenance rollback reuse")
        require(actor["kind"] == "head", "department head required")
        new(db, "tool", key)
        require(department_open(db, actor["department"]), "department is paused")
        tool = {
            "id": key,
            "department": actor["department"],
            "owner": actor_id,
            "purpose": text(body["purpose"], 180),
            "artifact_sha256": digest(body["artifact_sha256"]),
            "provenance": text(body["provenance"], 160),
            "rollback": text(body["rollback"], 160),
            "reuse": text(body["reuse"], 180),
            "status": "trial",
            "reviews": {},
        }
    else:
        tool = load(db, "tool", key)
        if action == "tool-revise":
            exact(body, "id artifact_sha256 provenance reuse")
            owns(actor, tool["department"])
            require(tool["status"] != "retired", "tool is retired")
            tool.update(
                artifact_sha256=digest(body["artifact_sha256"]),
                provenance=text(body["provenance"], 160),
                reuse=text(body["reuse"], 180),
                status="trial",
                reviews={},
            )
            tool.pop("trial_receipt", None)
        elif action == "tool-tested":
            exact(body, "id artifact_sha256 receipt_sha256")
            require(
                actor_id == policy["trial_runner"],
                "trusted trial runner required",
            )
            require(
                tool["status"] == "trial"
                and digest(body["artifact_sha256"]) == tool["artifact_sha256"],
                "trial artifact differs",
            )
            tool["trial_receipt"] = digest(body["receipt_sha256"])
        elif action == "tool-review":
            exact(body, "id verdict evidence artifact_sha256")
            require(
                actor_id in policy["tool_reviewers"] and actor_id != tool["owner"],
                "independent IT or Security review required",
            )
            require(tool["status"] == "trial", "tool is not in review")
            require(
                digest(body["artifact_sha256"]) == tool["artifact_sha256"],
                "reviewed artifact differs",
            )
            require(
                body["verdict"] in {"accept", "changes-required"}, "unknown verdict"
            )
            domain = policy["tool_reviewers"][actor_id]
            tool["reviews"][domain] = {
                "actor": actor_id,
                "verdict": body["verdict"],
                "evidence": digest(body["evidence"]),
            }
        elif action == "tool-promote":
            exact(body, "id")
            owns(actor, tool["department"])
            require(department_open(db, tool["department"]), "department is paused")
            require(not held(db, key), "tool is held")
            require(tool["status"] == "trial", "tool is not in review")
            require("trial_receipt" in tool, "isolated tool test missing")
            require(
                all(
                    tool["reviews"].get(gate, {}).get("verdict") == "accept"
                    for gate in ("technology", "security")
                ),
                "independent reviews required",
            )
            tool["status"] = "approved"
        else:
            exact(body, "id")
            owns(actor, tool["department"])
            tool["status"] = "retired"
    store(db, "tool", key, tool)
    return tool


def holds(
    db: sqlite3.Connection,
    policy: dict[str, Any],
    actor_id: str,
    action: str,
    body: Any,
) -> Any:
    exact(body, "id evidence reason")
    key = ident(body["id"])
    load(db, "tool", key)
    require(
        policy["actors"][actor_id]["kind"] == "chair"
        or actor_id in policy["tool_reviewers"],
        "oversight role required",
    )
    value = {
        "id": key,
        "actor": actor_id,
        "evidence": digest(body["evidence"]),
        "reason": text(body["reason"], 200),
        "status": "held",
    }
    if action == "clear":
        previous = load(db, "hold", key)
        require(
            previous["status"] == "held" and previous["actor"] != actor_id,
            "a distinct reviewer must clear an active hold",
        )
        require(
            policy["tool_reviewers"].get(previous["actor"]) != "security"
            or policy["actors"][actor_id]["kind"] == "chair"
            or actor_id in policy["security_hold_reviewers"],
            "independent authorization required for security hold",
        )
        value["status"] = "cleared"
    else:
        require(not held(db, key), "hold already active")
    store(db, "hold", key, value)
    return value


def job(
    db: sqlite3.Connection, actor: Any, actor_id: str, action: Any, body: Any
) -> Any:
    key = ident(body.get("id"))
    if action in {"delegate", "reassign"}:
        if action == "delegate":
            exact(body, "id objective role instruction")
            previous_id = None
        else:
            exact(body, "id objective role instruction replaces")
            previous_id = ident(body["replaces"])
        objective = load(db, "objective", ident(body["objective"]))
        load(db, "decision", objective["id"])
        role = load(db, "role", ident(body["role"]))
        owns(actor, role["department"])
        require(department_open(db, role["department"]), "department is paused")
        load(db, "commitment", f"{objective['id']}:{role['department']}")
        require(role["status"] == "active", "role cannot receive work")
        new(db, "job", key)
        if previous_id:
            previous = load(db, "job", previous_id)
            require(
                (previous["objective"], previous["department"])
                == (objective["id"], role["department"]),
                "replacement must remain within the same commitment",
            )
            expired = previous["status"] == "running" and (
                dt.datetime.fromisoformat(previous["lease_until"])
                <= dt.datetime.now(dt.UTC)
            )
            require(
                (previous["status"] in {"revoked", "blocked"} or expired)
                and not previous.get("superseded_by"),
                "only unresolved work can be reassigned once",
            )
            previous.update(status="revoked", superseded_by=key)
            store(db, "job", previous_id, previous)
        value = {
            "id": key,
            "objective": objective["id"],
            "role": role["id"],
            "revision": role["revision"],
            "department": role["department"],
            "host": role["host"],
            "harness": role["harness"],
            "instruction": text(body["instruction"]),
            "status": "queued",
            "replaces": previous_id,
        }
    else:
        require(actor["kind"] == "runner", "host runner required")
        value = load(db, "job", key)
        role = load(db, "role", value["role"])
        require(value["host"] == actor["host"], "wrong execution host")
        require(department_open(db, value["department"]), "department is paused")
        require(
            role["status"] == "active" and role["revision"] == value["revision"],
            "staff revision changed",
        )
        if action == "claim":
            exact(body, "id")
            require(value["status"] == "queued", "job was already claimed")
            value.update(
                status="running",
                runner=actor_id,
                started_at=iso(),
                lease_until=(
                    dt.datetime.now(dt.UTC) + dt.timedelta(seconds=LEASE_SECONDS)
                ).isoformat(),
            )
        elif action == "heartbeat":
            exact(body, "id")
            require(
                value["status"] == "running" and value["runner"] == actor_id,
                "runner does not own active claim",
            )
            require(
                dt.datetime.fromisoformat(value["lease_until"])
                > dt.datetime.now(dt.UTC),
                "claim expired",
            )
            value["lease_until"] = (
                dt.datetime.now(dt.UTC) + dt.timedelta(seconds=LEASE_SECONDS)
            ).isoformat()
        else:
            exact(body, "id receipt_sha256 outcome")
            require(
                value["status"] == "running" and value["runner"] == actor_id,
                "runner does not own active claim",
            )
            require(
                dt.datetime.fromisoformat(value["lease_until"])
                > dt.datetime.now(dt.UTC),
                "claim expired",
            )
            require(
                body["outcome"] in {"executed", "failed", "coverage-warning"},
                "invalid outcome",
            )
            value.update(
                status="completed" if body["outcome"] == "executed" else "blocked",
                receipt_sha256=digest(body["receipt_sha256"]),
                outcome=body["outcome"],
                finished_at=iso(),
            )
    store(db, "job", key, value)
    return value
