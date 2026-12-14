"""Check the budget, revocation and repeatability of a synthetic hosted tool run."""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from control_plane import run_record
from control_plane.sandbox.release import ROOT

FIXTURE = ROOT / "tests/fixtures/hosted_tools"
MODEL = "s7-classifier"
ENGINEER = "engineer"
LEAD = "lead"
ALIASES = {ENGINEER: "s7-engineer", LEAD: "s7-lead"}
COUNT = 6
# On a 4-item synthetic dataset, 0.25 lets one nondeterministic model flip pass
# replay while 0.75 still catches broken routing or random output; tightening
# causes false replay failures, while loosening masks real accuracy regressions.
TOLERANCE = 0.25
ACCURACY_FLOOR = 0.75
# Matches LiteLLM >= 1.113.1 HTTP codes for blocked keys (401/403) and
# budget_exceeded refusals (400/402/403/429). Re-test live refusals if the gateway changes.
DENIED = {401, 403}
BUDGET_STATUSES = {400, 402, 403, 429}


class QualificationError(ValueError):
    """A check failed; the diagnostic is safe to show the operator."""


class Backend(Protocol):
    def apply(self) -> None: ...
    def doctor(self) -> None: ...
    def reset(self) -> None: ...
    def worker(self, identity: str, operation: str, **fields: Any) -> Any: ...


def require(condition: bool, message: str) -> None:
    if not condition:
        raise QualificationError(message)


def money(value: Any) -> Decimal:
    amount = Decimal(str(value))
    require(amount.is_finite() and amount >= 0, "Invalid gateway dollar amount.")
    return amount


def task(dataset: dict[str, Any]) -> dict[str, Any]:
    prompt = "For each item write fruit or tool, in order, separated by spaces. Items: "
    return {
        "model": MODEL,
        "messages": [{"role": "user", "content": prompt + ", ".join(dataset["items"])}],
        "temperature": 0,
        "max_tokens": 16,
    }


def build_record(
    identity: str, dataset: dict[str, Any], result: dict[str, Any], path: Path
) -> dict[str, Any]:
    require(result["status"] == 200 and not result["budget"], "Completion failed.")
    require(
        result["cost"] is not None and money(result["cost"]) > 0,
        "Missing positive response cost.",
    )
    labels, expected = result["labels"], dataset["expected"]
    require(len(labels) == len(expected), "Model returned the wrong number of labels.")
    accuracy = sum(a == b for a, b in zip(labels, expected, strict=True)) / len(
        expected
    )
    require(accuracy >= ACCURACY_FLOOR, "Model accuracy fell below the floor.")
    output = (json.dumps(labels) + "\n").encode()
    provenance = run_record.Provenance(
        uses_llm=True,
        definition_sha256=run_record.hash_json(
            {"request": task(dataset), "score": "fraction-correct"}
        ),
        definition_version="s7-v1",
        input_sha256=run_record.hash_bytes((FIXTURE / "dataset.json").read_bytes()),
        output_sha256=run_record.hash_bytes(output),
    )
    gateway = run_record.build_gateway(
        run_record.HostedTool(
            name="pipeline-llm", kind="http", model=MODEL, key_alias=ALIASES[identity]
        ),
        provenance,
        [
            run_record.Attempt(
                litellm_call_id=result["call_id"], response_cost=result["cost"]
            )
        ],
    )
    run = run_record.build_run_record(
        gateway,
        output_path="/opt/files/outputs/" + path.name,
        replay={
            "mode": "metrics",
            "metrics": {"accuracy": {"value": accuracy, "abs_tolerance": TOLERANCE}},
        },
    )
    path.write_bytes(output)
    return run


def accounts(backend: Backend, ceiling: Decimal) -> dict[str, Any]:
    engineer: dict[str, Any] = backend.worker(ENGINEER, "account")
    lead = backend.worker(LEAD, "account")
    for who, info in ((ENGINEER, engineer), (LEAD, lead)):
        require(
            info["alias"] == ALIASES[who],
            "Expected each worker to use its own named key.",
        )
        require(
            money(info["team_budget"]) == ceiling,
            "Gateway team ceiling differs from the qualification ceiling.",
        )
        require(
            money(info["key_budget"]) > ceiling,
            "The key budget must not mask the team budget.",
        )
    require(
        engineer["parallel"] == COUNT,
        "The engineer's concurrency limit must not mask the team budget.",
    )
    require(
        bool(engineer["team"]) and engineer["team"] == lead["team"],
        "Expected keys from the same project team.",
    )
    return engineer


def batch_result(
    results: list[dict[str, Any]], maximum: Decimal
) -> tuple[list[dict[str, Any]], Decimal]:
    require(len(results) == COUNT, "Wrong number of batch responses.")
    accepted = [row for row in results if row["status"] == 200 and not row["budget"]]
    refusals = [
        row for row in results if row["status"] in BUDGET_STATUSES and row["budget"]
    ]
    require(
        0 < len(accepted) <= 2 and len(accepted) + len(refusals) == COUNT,
        "Expected one or two completions and only budget errors for excess calls.",
    )
    costs = [money(row["cost"]) for row in accepted if row["cost"] is not None]
    require(
        len(costs) == len(accepted) and all(0 < cost <= maximum for cost in costs),
        "Missing or out-of-range completion cost.",
    )
    require(
        all(row["cost"] is None or money(row["cost"]) == 0 for row in refusals),
        "A refused request reported spend.",
    )
    return accepted, sum(costs, Decimal(0))


def save(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")


def baseline(
    backend: Backend, dataset: dict[str, Any], maximum: Decimal, evidence: Path
) -> str:
    ceiling = maximum * 2
    before = accounts(backend, ceiling)
    require(money(before["spend"]) == 0, "Use a fresh team with zero spend.")
    results = backend.worker(ENGINEER, "batch", payload=task(dataset), count=COUNT)
    accepted, cost = batch_result(results, maximum)
    original = build_record(
        ENGINEER, dataset, accepted[0], evidence / "original-labels.json"
    )
    save(evidence / "original-record.json", original)
    print(
        f"Batch: {len(accepted)} succeeded; {COUNT - len(accepted)} were refused for budget."
    )
    input("Wait for the gateway to post all batch spend, then press Enter. ")
    settled = accounts(backend, ceiling)
    require(settled["team"] == before["team"], "Gateway team changed during the batch.")
    spend = money(settled["spend"])
    require(
        0 < cost <= spend <= ceiling,
        "Settled team spend is incomplete or exceeds the ceiling.",
    )
    save(
        evidence / "budget.json",
        {
            "requests": COUNT,
            "accepted": len(accepted),
            "budget_refused": COUNT - len(accepted),
            "request_max_usd": str(maximum),
            "ceiling_usd": str(ceiling),
            "response_cost_usd": str(cost),
            "team_spend_usd": str(spend),
        },
    )
    return str(before["team"])


def revoke(backend: Backend, dataset: dict[str, Any]) -> None:
    require(
        backend.worker(ENGINEER, "models") == 200,
        "Engineer key was not active before the block.",
    )
    input("Block s7-engineer in LiteLLM. Press Enter as soon as the block succeeds. ")
    denied = backend.worker(ENGINEER, "complete", payload=task(dataset))
    require(
        denied["status"] in DENIED
        and not denied["budget"]
        and (denied["cost"] is None or money(denied["cost"]) == 0),
        "The installed key was not refused for authorization immediately after the block.",
    )
    require(
        backend.worker(ENGINEER, "models") in DENIED,
        "The blocked key still reaches the model list.",
    )
    require(
        backend.worker(LEAD, "models") == 200, "The independent grant must still work."
    )
    print(
        "The first post-block completion was refused for authorization; lead key still works."
    )
    input(
        "Unblock only s7-engineer so the same configuration can be reapplied, then press Enter. "
    )


def run(backend: Backend, maximum: Decimal, evidence: Path) -> None:
    dataset = json.loads((FIXTURE / "dataset.json").read_bytes())
    backend.apply()
    backend.doctor()
    team = baseline(backend, dataset, maximum, evidence)
    revoke(backend, dataset)
    backend.reset()
    backend.doctor()
    input(
        "Raise only the same team's budget to three times the request maximum, then press Enter. "
    )
    active = accounts(backend, maximum * 3)
    require(active["team"] == team, "Replay must use the original project team.")
    result = backend.worker(LEAD, "complete", payload=task(dataset))
    replay = build_record(LEAD, dataset, result, evidence / "replay-labels.json")
    save(evidence / "replay-record.json", replay)
    original = json.loads((evidence / "original-record.json").read_bytes())
    require(
        run_record.compare_replay(original, replay),
        "Reviewer metrics are outside the recorded tolerance.",
    )
    save(
        evidence / "result.json",
        {
            "preflight": "pass",
            "initial_doctor": "pass",
            "budget": "pass",
            "revocation": "pass",
            "reset_doctor": "pass",
            "reviewer_replay": "pass",
        },
    )
    print(
        "The lead replayed the recorded input under its own grant and met the declared tolerance."
    )
