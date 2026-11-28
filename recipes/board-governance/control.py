"""Organization authority and durable intents. The operator owns this process and policy."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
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


class Control:
    def __init__(self, database: str | Path, policy: str | Path) -> None:
        self.database = Path(database)
        self.policy = json.loads(Path(policy).read_text())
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
