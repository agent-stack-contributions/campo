"""Executable tests for CAM-1063 slice 1 record schemas and shared hashes.

The TypeScript hash is executed from the Campo patch under Node, and the
Python hash_json must agree on every shared example. Payloads are checked
against the JSON schema that ships in config/schemas, not by string search.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest
from jsonschema import Draft202012Validator

from control_plane.run_record import hash_json
from tests.test_paperclip_zulip_reliability import extract_added_file, run_node

ROOT = Path(__file__).resolve().parents[1]
IMAGE = ROOT / "components/orchestration/paperclip/image"
PATCH = "paperclip-campo-records.patch"
SCHEMA = ROOT / "config/schemas/campo-record.schema.json"
HEX40 = "a" * 40
HEX64 = "b" * 64


def _schema() -> dict[str, Any]:
    data = cast(dict[str, Any], json.loads(SCHEMA.read_text(encoding="utf-8")))
    Draft202012Validator.check_schema(data)
    return data


def _envelope(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": "campo-record/1",
        "kind": kind,
        "id": "record-1",
        "company_id": "company-1",
        "issue_id": "issue-1",
        "created_at": "2026-12-27T00:00:00Z",
        "actor": {
            "type": "agent",
            "agent_id": "agent-1",
            "user_id": None,
            "run_id": "run-1",
            "source": "agent_key",
        },
        "key": "key-1",
        "payload": payload,
        "payload_sha256": HEX64,
    }


def _evidence(deliverable_id: str) -> dict[str, Any]:
    return {
        "deliverable_id": deliverable_id,
        "base": HEX40,
        "tree": "c" * 40,
        "diff_sha256": HEX64,
        "acceptance": ["works"],
        "source_excerpts": [],
        "test_inputs": [],
        "commands": ["pytest"],
        "results": [{"expected": "pass", "actual": "pass"}],
        "limitations": [],
        "addresses": [],
        "files": [{"path": "a.ts", "sha256": "d" * 64}],
    }


def test_shared_hash_examples_agree_in_python_and_typescript() -> None:
    examples = json.loads(
        extract_added_file(
            PATCH, "server/src/__tests__/campo-record-hash-examples.json"
        )
    )["examples"]
    assert examples, "shared hash examples must not be empty"
    hash_ts = extract_added_file(PATCH, "server/src/services/campo-record-hash.ts")
    script = (
        'const p = await import(urls["hash.ts"]);'
        f"const examples = {json.dumps(examples)};"
        "const results = examples.map((example) => ({"
        "  name: example.name, got: p.hashCampoRecordJson(example.payload),"
        "  want: example.sha256,"
        "}));"
        "let floatRejected = false;"
        "try { p.hashCampoRecordJson({ amount: 1.5 }); } catch { floatRejected = true; }"
        "let unsafeRejected = false;"
        "try { p.hashCampoRecordJson({ amount: 9007199254740993 }); } catch { unsafeRejected = true; }"
        "let largeRejected = false;"
        "try { p.hashCampoRecordJson({ amount: 1000000000000000000000 }); } catch { largeRejected = true; }"
        "let loneSurrogateRejected = false;"
        'try { p.hashCampoRecordJson({ note: "\\uD800" }); } catch { loneSurrogateRejected = true; }'
        "return { results, floatRejected, unsafeRejected, largeRejected, loneSurrogateRejected };"
    )
    out = run_node(script, {"hash.ts": hash_ts})
    assert all(result["got"] == result["want"] for result in out["results"])
    assert out["floatRejected"] is True
    assert out["unsafeRejected"] is True
    assert out["largeRejected"] is True
    assert out["loneSurrogateRejected"] is True


def test_python_hash_json_matches_every_shared_example() -> None:
    examples = json.loads(
        extract_added_file(
            PATCH, "server/src/__tests__/campo-record-hash-examples.json"
        )
    )["examples"]
    for example in examples:
        assert hash_json(example["payload"]) == example["sha256"], example["name"]
    with pytest.raises(ValueError, match="finite JSON value"):
        hash_json({"amount": float("nan")})


def test_envelope_schema_accepts_two_deliverables_on_one_task() -> None:
    validator = Draft202012Validator(_schema())
    first = _envelope("evidence", _evidence("deliverable-1"))
    second = _envelope("evidence", _evidence("deliverable-2"))
    assert validator.is_valid(first)
    assert validator.is_valid(second)
    assert first["payload"]["deliverable_id"] != second["payload"]["deliverable_id"]


def test_envelope_schema_rejects_verified_receipt_without_evidence() -> None:
    validator = Draft202012Validator(_schema())
    receipt = {
        "deliverable_id": "d-1",
        "stage": "verified",
        "external_id": "ext-1",
        "publisher": "publisher",
        "read_back_sha256": HEX64,
    }
    envelope = _envelope("receipt", receipt)
    assert not validator.is_valid(envelope)
    assert validator.is_valid(
        _envelope("receipt", {**receipt, "evidence_id": "evidence-1"})
    )


def test_one_migration_only_and_journal_advances_from_0337() -> None:
    patch = (IMAGE / PATCH).read_text(encoding="utf-8")
    new_migrations = [
        line
        for line in patch.splitlines()
        if line.startswith("diff --git a/packages/db/src/migrations/")
        and ".sql" in line
    ]
    assert new_migrations == [
        "diff --git a/packages/db/src/migrations/0338_campo_records.sql "
        "b/packages/db/src/migrations/0338_campo_records.sql"
    ]
    assert '"tag": "0338_campo_records"' in patch
    assert '"idx": 338' in patch
    sql = extract_added_file(PATCH, "packages/db/src/migrations/0338_campo_records.sql")
    assert 'CREATE TABLE "campo_records"' in sql
    assert "campo_records_company_issue_kind_key_idx" in sql
    assert "campo_records_supersedes_idx" in sql
    assert "BEFORE UPDATE OR DELETE" in sql
    # The upgrade path is the journal order: 0337 stays, 0338 follows it.
    assert patch.index('"tag": "0337_task_activity_index"') < patch.index(
        '"tag": "0338_campo_records"'
    )


def test_patch_filters_payloads_before_hashing() -> None:
    service = extract_added_file(PATCH, "server/src/services/campo-records.ts")
    filter_at = service.index("filterCampoRecordPayload(input.payload)")
    hash_at = service.index("hashCampoRecordJson(payload)")
    assert filter_at < hash_at
    assert "validateCampoRecordPayload" in service


def test_serialized_route_responses_validate_against_schema() -> None:
    validator = Draft202012Validator(_schema())
    serializer_ts = extract_added_file(
        PATCH, "server/src/services/campo-record-serialize.ts"
    )
    script = (
        'const mod = await import(urls["serialize.ts"]);'
        "const postRow = {"
        '  schema: "campo-record/1", kind: "deliverable", id: "rec-1",'
        '  companyId: "co-1", issueId: "iss-1",'
        '  createdAt: new Date("2026-12-28T14:00:00.000Z"),'
        '  actor: { type: "agent", agentId: "ag-1", userId: null, runId: "run-1", source: "agent_key" },'
        '  key: "d-1", supersedes: null, blind: null,'
        '  payload: { outcome: "Ship", audience: "field", owner: "lead", destination: "git:pr", required: true },'
        f'  payloadSha256: "{HEX64}",'
        "};"
        "const getFresh = {"
        "  ...postRow,"
        '  actor: { type: "board", agentId: null, userId: "u-1", runId: null, source: "session" },'
        "  stale: false,"
        "};"
        "const getStale = { ...getFresh, stale: true };"
        "return {"
        "  raw: { ...postRow, createdAt: postRow.createdAt.toISOString() },"
        "  post: mod.serializeCampoRecord(postRow),"
        "  getFresh: mod.serializeCampoRecord(getFresh),"
        "  getStale: mod.serializeCampoRecord(getStale),"
        "};"
    )
    out = run_node(script, {"serialize.ts": serializer_ts})
    assert not validator.is_valid(out["raw"])
    for key in ("post", "getFresh", "getStale"):
        assert validator.is_valid(out[key]), validator.iter_errors(out[key])
    assert "stale" not in out["post"]
    assert out["getFresh"]["stale"] is False
    assert out["getStale"]["stale"] is True
    routes_ts = extract_added_file(PATCH, "server/src/routes/campo-records.ts")
    assert "serializeCampoRecord(result.record)" in routes_ts
    assert ".map(serializeCampoRecord)" in routes_ts
    assert routes_ts.index("assertCompanyAccess(req, companyId)") < routes_ts.index(
        "await resolveIssueId(companyId"
    )
