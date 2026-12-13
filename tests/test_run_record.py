import json
from copy import deepcopy
from dataclasses import replace
from decimal import localcontext
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from control_plane.run_record import (
    Attempt,
    HostedTool,
    Provenance,
    build_gateway,
    build_run_record,
    compare_replay,
    hash_bytes,
    hash_json,
    validate_run_record,
)

PATH = "/opt/files/outputs/run/result.json"
TOOL = HostedTool(
    name="judge", kind="http", model="gpt-4.1-2025-04-14", key_alias="judge-lead"
)
PROVENANCE = Provenance(
    uses_llm=True,
    definition_version="v1",
    definition_sha256=hash_json({"step": "judge"}),
    input_sha256=hash_bytes(b"input"),
    output_sha256=hash_bytes(b"output"),
)


def _metrics(value=0.3, tolerance=0.1):
    return {
        "mode": "metrics",
        "metrics": {"accuracy": {"value": value, "abs_tolerance": tolerance}},
    }


def _hosted():
    return build_run_record(
        build_gateway(TOOL, PROVENANCE, []), output_path=PATH, replay=_metrics()
    )


def test_shared_schema_validates_serialized_record():
    path = Path(__file__).resolve().parents[1] / "config/schemas/run-record.schema.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    record = json.loads(json.dumps(_hosted()))
    validator = Draft202012Validator(schema)
    assert validator.is_valid(record)
    record["replay"] = {"mode": "exact"}
    assert not validator.is_valid(record)


def test_hashes_stable_for_json_but_sensitive_to_output_bytes():
    assert (
        hash_bytes(b"abc")
        == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )
    assert hash_json({"b": [1, 2], "a": "x"}) == hash_bytes(b'{"a":"x","b":[1,2]}')
    assert hash_json({"a": "x", "b": [2, 1]}) != hash_json({"a": "x", "b": [1, 2]})
    assert hash_bytes(b"output") != hash_bytes(b"output\n")
    with pytest.raises(ValueError, match="finite JSON"):
        hash_json({"metric": float("nan")})


def test_gateway_aggregates_observed_attempts_including_a_dual_refusal():
    with localcontext(prec=1):
        gateway = build_gateway(
            TOOL,
            PROVENANCE,
            iter(
                [
                    Attempt(litellm_call_id="chatcmpl-a", response_cost="0.01"),
                    Attempt(litellm_call_id="chatcmpl-b", response_cost="2e-2"),
                    Attempt(rate_limit_429=True, budget_refused=True),
                    Attempt(rate_limit_429=True),
                ]
            ),
        )
    assert gateway == {
        "tool_name": TOOL.name,
        "kind": "http",
        "model": TOOL.model,
        "key_alias": TOOL.key_alias,
        "uses_llm": True,
        "definition_version": PROVENANCE.definition_version,
        "definition_sha256": PROVENANCE.definition_sha256,
        "input_sha256": PROVENANCE.input_sha256,
        "output_sha256": PROVENANCE.output_sha256,
        "litellm_call_ids": ["chatcmpl-a", "chatcmpl-b"],
        "request_count": 4,
        "response_cost_usd": "0.03",
        "refusals": {"rate_limit_429": 2, "budget": 1},
    }


@pytest.mark.parametrize(
    "cost", ["nan", "Infinity", "-0.01", "1,2", "1e99999", " 0.01", ""]
)
def test_rejects_bad_cost_headers_without_echoing_them(cost):
    with pytest.raises(ValueError, match=r"[Cc]ost"):
        build_gateway(TOOL, PROVENANCE, [Attempt(response_cost=cost)])


@pytest.mark.parametrize(
    "raw",
    [
        "sk-test-credential",
        "sk-proj-ABC123",
        "Bearer test",
        "api-key-test",
        "ghp_example",
        "sk-test\n",
    ],
)
def test_rejects_raw_credential_instead_of_alias_without_leaking_it(raw):
    with pytest.raises(ValueError, match="does not match the schema") as exc:
        build_gateway(replace(TOOL, key_alias=raw), PROVENANCE, [])
    assert raw not in str(exc.value)


@pytest.mark.parametrize(
    "field", ["raw_key", "api_key", "authorization", "response_body"]
)
def test_rejects_unexpected_gateway_fields(field):
    record = _hosted()
    record["gateway"][field] = "not-for-the-document"
    with pytest.raises(ValueError, match="does not match the schema") as exc:
        validate_run_record(record)
    assert "not-for-the-document" not in str(exc.value)


def test_rejects_probable_key_in_model_or_call_id():
    with pytest.raises(ValueError, match="does not match the schema"):
        build_gateway(replace(TOOL, model="openai/sk-test-credential"), PROVENANCE, [])
    with pytest.raises(ValueError, match="does not match the schema"):
        build_gateway(TOOL, PROVENANCE, [Attempt(litellm_call_id="sk-test-credential")])


@pytest.mark.parametrize(
    "change", [{"model": None}, {"key_alias": None}, {"cli_version": "1.2.3"}]
)
def test_requires_valid_http_tool_fields(change):
    with pytest.raises(ValueError, match="does not match the schema"):
        build_gateway(replace(TOOL, **change), PROVENANCE, [])


def test_records_cli_version_and_http_endpoint_version():
    cli = HostedTool(name="codex", kind="cli", key_alias=None, cli_version="1.2.3")
    gateway = build_gateway(cli, PROVENANCE, [])
    assert gateway["key_alias"] is None
    assert gateway["cli_version"] == "1.2.3"
    with pytest.raises(ValueError, match="does not match the schema"):
        build_gateway(replace(cli, cli_version="latest"), PROVENANCE, [])
    decision = replace(TOOL, model=None, endpoint_version="v3")
    assert build_gateway(decision, PROVENANCE, [])["endpoint_version"] == "v3"
    with pytest.raises(ValueError, match="does not match the schema"):
        build_gateway(replace(decision, model=TOOL.model), PROVENANCE, [])


def test_duplicate_ids_and_inconsistent_aggregates_are_rejected():
    attempt = Attempt(litellm_call_id="chatcmpl-a", response_cost="0.2")
    with pytest.raises(ValueError, match="does not match the schema"):
        build_gateway(TOOL, PROVENANCE, [attempt, attempt])
    gateway = build_gateway(TOOL, PROVENANCE, [attempt])
    gateway["refusals"]["budget"] = 2
    with pytest.raises(ValueError, match="exceed requests"):
        build_run_record(gateway, output_path=PATH, replay=_metrics())
    gateway.update(
        request_count=0,
        litellm_call_ids=[],
        refusals={"rate_limit_429": 0, "budget": 0},
    )
    with pytest.raises(ValueError, match="requires at least one request"):
        build_run_record(gateway, output_path=PATH, replay=_metrics())


@pytest.mark.parametrize(
    "path",
    [
        None,
        "/opt/files/outputs/../secret",
        "/opt/files/outputs/x/..",
        "/opt/files/outputs//result",
        "/opt/files/outputs-elsewhere/x",
        "/opt/files/inputs/out",
    ],
)
def test_rejects_missing_or_unsafe_output_path_when_output_has_hash(path):
    with pytest.raises(ValueError, match="does not match the schema"):
        build_run_record(
            build_gateway(TOOL, PROVENANCE, []), output_path=path, replay=_metrics()
        )


def test_refusal_only_run_can_be_recorded_but_does_not_pass_without_metrics():
    gateway = build_gateway(
        replace(TOOL, key_alias="judge-reviewer"),
        replace(PROVENANCE, output_sha256=None),
        [Attempt(budget_refused=True)],
    )
    refused = build_run_record(gateway, output_path=None, replay=_metrics(value=None))
    assert refused["gateway"]["refusals"]["budget"] == 1
    assert not compare_replay(_hosted(), refused)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0.2, True), (0.4, True), (0.40000000000001, False), (0.19999999999999, False)],
)
def test_metric_replay_uses_original_absolute_tolerance(value, expected):
    gateway = build_gateway(
        replace(TOOL, key_alias="judge-reviewer"),
        replace(PROVENANCE, output_sha256=hash_bytes(b"different")),
        [],
    )
    replayed = build_run_record(
        gateway, output_path=PATH, replay=_metrics(value, tolerance=100)
    )
    assert compare_replay(_hosted(), replayed) is expected


def test_replay_checks_all_metrics_and_declared_step_identity():
    baseline = _hosted()
    baseline["replay"]["metrics"]["recall"] = {"value": 0.9, "abs_tolerance": 0.01}
    assert not compare_replay(baseline, _hosted())
    changed = deepcopy(baseline)
    changed["replay"]["metrics"]["recall"]["value"] = 0.8
    assert not compare_replay(baseline, changed)
    for key, value in [
        ("input_sha256", hash_bytes(b"changed")),
        ("definition_sha256", hash_bytes(b"changed")),
        ("definition_version", "v2"),
        ("model", "other-model"),
    ]:
        changed = deepcopy(baseline)
        changed["gateway"][key] = value
        assert not compare_replay(baseline, changed)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("value", float("inf")),
        ("value", True),
        ("abs_tolerance", float("nan")),
        ("abs_tolerance", -0.01),
    ],
)
def test_rejects_invalid_metrics(key, value):
    record = _hosted()
    record["replay"]["metrics"]["accuracy"][key] = value
    with pytest.raises(ValueError, match="Run record"):
        validate_run_record(record)


def test_exact_mode_compares_output_bytes_and_rejects_missing_output():
    local = replace(PROVENANCE, uses_llm=False)
    exact = {"mode": "exact"}
    original = build_run_record(local, output_path=PATH, replay=exact)
    same = build_run_record(
        local, output_path="/opt/files/outputs/reviewer/result.json", replay=exact
    )
    different = build_run_record(
        replace(local, output_sha256=hash_bytes(b"output\n")),
        output_path=PATH,
        replay=exact,
    )
    missing = build_run_record(
        replace(local, output_sha256=None), output_path=None, replay=exact
    )
    assert compare_replay(original, same)
    assert not compare_replay(original, different)
    assert not compare_replay(missing, missing)
    with pytest.raises(ValueError, match="does not match the schema"):
        build_run_record(local, output_path=PATH, replay=_metrics())
