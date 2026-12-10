"""Bounded fixture projection; live measured intake is not admitted."""

import json
import os
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

BUCKET = "bounded-campo-code-change-v1"
DAY = 86400
PANELS: dict[str, tuple[str, set[str], dict[str, Any]]] = {
    "paid_usage": ("observed", {"USD_minor", "EUR_minor"}, {}),
    "subscription": ("allocation", {"requests", "tokens"}, {"allocated": "number"}),
    "electricity": (
        "estimate",
        {"kWh"},
        {"rate": "number", "currency": {"USD", "EUR"}},
    ),
    "hardware": ("planning", {"USD_minor", "EUR_minor"}, {"basis": {"amortized"}}),
}
SETUP_FIELDS = ("model", "effort", "context", "serving", "hermes", "tools")
REGISTRY = {
    "snapshot": {"snap-1", "snap-2"},
    "task": {f"task-{i}" for i in range(1, 7)},
    "attempt": {f"attempt-{i}" for i in range(1, 9)},
    "run": {f"run-{i}" for i in range(1, 9)},
    "setup": {"setup-1", "setup-2", "setup-3"},
    "actor": {"actor-1", "actor-2", "actor-3"},
    "repo": {"repo-1"},
    "pr": {f"pr-{i}" for i in range(1, 7)},
    "revision": {f"rev-{i}" for i in range(1, 9)},
    "check": {f"check-{i}" for i in range(1, 17)},
    "review": {f"review-{i}" for i in range(1, 9)},
    "receipt": {f"receipt-{i}" for i in range(1, 9)},
    **{field: {f"{field}-1", f"{field}-2"} for field in SETUP_FIELDS},
}


def require(condition: bool) -> None:
    if not condition:
        raise ValueError("invalid_fixture")


def epoch(value: str) -> int:
    date = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    require(date.strftime("%Y-%m-%dT%H:%M:%SZ") == value)
    return int((date - datetime(1970, 1, 1)).total_seconds())


def bounded_number(value: Any) -> bool:
    return (
        isinstance(value, (float, int))
        and not isinstance(value, bool)
        and 0 <= value <= 10**12
    )


def valid_value(value: Any, rule: Any) -> bool:
    if isinstance(rule, list):
        return (
            isinstance(value, list)
            and len(value) <= 16
            and all(valid_value(item, rule[0]) for item in value)
        )
    if rule == "bool":
        return isinstance(value, bool)
    if rule == "number":
        return bounded_number(value)
    if not isinstance(value, str):
        return False
    if rule == "time":
        return len(value) == 20 and isinstance(epoch(value), int)
    return value in (rule if isinstance(rule, set) else REGISTRY[rule])


def record(value: Any, fields: dict[str, Any]) -> dict[str, Any]:
    require(isinstance(value, dict) and value.keys() == fields.keys())
    require(all(valid_value(value[key], rule) for key, rule in fields.items()))
    return {
        key: sorted(set(value[key])) if isinstance(rule, list) else value[key]
        for key, rule in fields.items()
    }


REVISION = {"repo": "repo", "pr": "pr", "head": "revision"}
SCHEMAS: dict[str, dict[str, Any]] = {
    "setups": {
        "id": "setup",
        **dict(zip(SETUP_FIELDS, SETUP_FIELDS, strict=True)),
        "approved": "bool",
        "start": "time",
        "end": "time",
    },
    "agents": {"id": "actor", "intended_setup": "setup"},
    "tasks": {
        "id": "task",
        "bucket": {BUCKET, "other"},
        "start": "time",
        "terminal": "time",
        "outcome": {"accepted", "rejected", "unaccepted", "open"},
        "complete": "bool",
    },
    "attempts": {
        "id": "attempt",
        "task": "task",
        "run": "run",
        "agent": "actor",
        "setup": "setup",
        "start": "time",
        "end": "time",
        **REVISION,
        "implementers": ["actor"],
    },
    "checks": {
        "id": "check",
        **REVISION,
        "tested": "revision",
        "at": "time",
        "context": {"test", "lint"},
        "state": {"passed", "failed", "skipped", "canceled"},
    },
    "reviews": {
        "id": "review",
        **REVISION,
        "actor": "actor",
        "at": "time",
        "state": {"approved", "changes_requested", "rejected"},
    },
}
MANIFEST = {
    "schema": {"advisory-input-v1"},
    "class": {"FIXTURE"},
    "snapshot": "snapshot",
    "captured_at": "time",
    "coverage_start": "time",
    "coverage_end": "time",
    "complete": "bool",
}
COST_FIELDS = {
    "id": "receipt",
    "source": {"native_billing", "quota_meter", "local_meter", "plan"},
    "at": "time",
    "start": "time",
    "end": "time",
    "allocation": {"run", "shared"},
    "runs": ["run"],
    "amount": "number",
}


def cost_record(value: Any) -> dict[str, Any]:
    require(isinstance(value, dict) and isinstance(value.get("panel"), str))
    panel = value["panel"]
    require(panel in PANELS)
    _, units, extra = PANELS[panel]
    # Billing records show paid usage. Quota meters support an allocation, local
    # meters support an electricity estimate, and hardware plans allocate capacity.
    # Keep these sources distinct so an estimate or planning amount cannot count as a charge.
    source = {
        "paid_usage": "native_billing",
        "subscription": "quota_meter",
        "electricity": "local_meter",
        "hardware": "plan",
    }
    row = record(value, {**COST_FIELDS, "panel": {panel}, "unit": units, **extra})
    require(row["source"] == source[panel])
    require(epoch(row["start"]) <= epoch(row["end"]) <= epoch(row["at"]))
    if panel == "paid_usage":
        require(type(row["amount"]) is int)
    return row


def unique(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = row["id"]
        require(key not in seen or seen[key] == row)
        seen[key] = row
    return [seen[key] for key in sorted(seen)]


def project(value: Any) -> dict[str, Any]:
    require(isinstance(value, dict) and value.keys() == {"manifest", "costs", *SCHEMAS})
    manifest = record(value["manifest"], MANIFEST)
    require(
        epoch(manifest["coverage_start"])
        <= epoch(manifest["coverage_end"])
        <= epoch(manifest["captured_at"])
    )
    result: dict[str, Any] = {"manifest": manifest}
    for key in (*SCHEMAS, "costs"):
        rows = value[key]
        require(isinstance(rows, list) and len(rows) <= 64)
        result[key] = unique(
            [
                cost_record(row) if key == "costs" else record(row, SCHEMAS[key])
                for row in rows
            ]
        )
    return result


def json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def readonly(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NONBLOCK)


def load(path: Path) -> dict[str, Any]:
    with open(path, "rb", opener=readonly) as stream:
        require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode))
        payload = stream.read(65537)
    require(len(payload) <= 65536)
    return project(json.loads(payload, object_pairs_hook=json_object))
