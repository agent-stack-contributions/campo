"""Check qualification decisions and exercise the real worker client without paid calls."""

import json
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Barrier, Lock, Thread
from typing import Any

import pytest

from control_plane import run_record
from control_plane.sandbox import settings
from qualification.hosted_tools import scenario, worker
from qualification.hosted_tools.__main__ import GRANTED, UNGRANTED, check_doctor


class Backend:
    def __init__(self) -> None:
        self.operations: list[str] = []
        self.spend = "0"
        self.ceiling = "0.02"
        self.blocked = False

    def apply(self) -> None:
        self.operations.append("apply")

    def doctor(self) -> None:
        self.operations.append("doctor")

    def reset(self) -> None:
        self.operations.append("reset")

    def worker(self, identity: str, operation: str, **fields: Any) -> Any:
        self.operations.append(f"{identity}/{operation}")
        if operation == "account":
            return {
                "alias": scenario.ALIASES[identity],
                "team": "test-team",
                "key_budget": 1,
                "parallel": 6,
                "team_budget": self.ceiling,
                "spend": self.spend,
            }
        if operation == "models":
            return 403 if self.blocked and identity == scenario.ENGINEER else 200
        if operation == "batch":
            assert fields["count"] == 6
            accepted = result(200, cost="0.01")
            return [accepted, accepted] + [result(400, budget=True)] * 4
        if identity == scenario.ENGINEER:
            assert self.blocked
            return result(403)
        return result(200, cost="0.01", labels=["fruit", "fruit", "fruit", "tool"])


def result(
    status: int,
    *,
    cost: str | None = None,
    budget: bool = False,
    labels: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "cost": cost,
        "budget": budget,
        "call_id": None,
        "labels": labels or ["fruit", "tool", "fruit", "tool"],
    }


def test_fixture_declares_only_two_grants(monkeypatch):
    monkeypatch.setattr(
        settings,
        "host_settings",
        lambda: {
            "connections": {"s7-workload": {"port": 4000}, "s7-codex": {"port": 4001}}
        },
    )
    config = settings.load(
        scenario.FIXTURE / "sandbox.yml", default_revision=lambda: "a" * 40
    )
    assert {peer["id"] for peer in config["organization"]["peers"]} == {
        "engineer",
        "observer",
    }
    tools = config["project_tools"]
    assert set(tools) == {"pipeline-llm", "codex"}
    assert tools["pipeline-llm"]["models"] == [scenario.MODEL]
    assert tools["pipeline-llm"]["expect"]["max_parallel_requests"] == scenario.COUNT
    assert tools["codex"]["package"] == "npm:@openai/codex@0.170.0"
    for tool in tools.values():
        assert set(tool["grants"]) == {"engineer", "lead"}
        assert len(set(tool["grants"].values())) == 2


def test_run_checks_the_reset_and_replays_from_disk(tmp_path, monkeypatch):
    backend = Backend()

    def operator(prompt: str) -> str:
        if prompt.startswith("Wait"):
            backend.spend = "0.02"
        elif prompt.startswith("Block"):
            backend.blocked = True
        elif prompt.startswith("Unblock"):
            backend.blocked = False
        elif prompt.startswith("Raise"):
            assert backend.operations[-2:] == ["reset", "doctor"]
            backend.ceiling = "0.03"
        else:
            pytest.fail("Unexpected operator action")
        return ""

    monkeypatch.setattr("builtins.input", operator)
    scenario.run(backend, Decimal("0.01"), tmp_path)
    original = json.loads((tmp_path / "original-record.json").read_bytes())
    replay = json.loads((tmp_path / "replay-record.json").read_bytes())
    assert original["gateway"]["key_alias"] == "s7-engineer"
    assert replay["gateway"]["key_alias"] == "s7-lead"
    assert backend.operations[:2] == ["apply", "doctor"]
    assert backend.operations[-1] == "lead/complete"
    assert run_record.compare_replay(original, replay)
    assert original["gateway"]["output_sha256"] == run_record.hash_bytes(
        (tmp_path / "original-labels.json").read_bytes()
    )
    replay["replay"]["metrics"]["accuracy"]["value"] = 0.5
    assert not run_record.compare_replay(original, replay)


@pytest.mark.parametrize(
    "bad",
    [
        result(429),
        result(200, cost="0.01"),
        result(200),
        result(400, budget=True, cost="0.001"),
    ],
)
def test_batch_rejects_non_budget_failures_over_admission_and_bad_cost(bad):
    rows = [result(200, cost="0.01"), result(200, cost="0.01"), bad] + [
        result(400, budget=True)
    ] * 3
    with pytest.raises(scenario.QualificationError):
        scenario.batch_result(rows, Decimal("0.01"))


def test_requires_settled_team_spend(tmp_path, monkeypatch):
    dataset = json.loads((scenario.FIXTURE / "dataset.json").read_bytes())
    monkeypatch.setattr("builtins.input", lambda _prompt: "")
    with pytest.raises(ValueError, match="Settled team spend"):
        scenario.baseline(Backend(), dataset, Decimal("0.01"), tmp_path)


def test_budget_refusal_does_not_count_as_revocation(monkeypatch):
    backend = Backend()
    monkeypatch.setattr(
        backend,
        "worker",
        lambda *_args, **_kwargs: (
            200 if _args[1] == "models" else result(403, budget=True)
        ),
    )
    monkeypatch.setattr("builtins.input", lambda _: "")
    with pytest.raises(ValueError, match="refused for authorization"):
        scenario.revoke(backend, {"items": ["apple"]})


def test_doctor_requires_the_named_negative_check():
    roster = [
        {"identity": who, "id": who, "state": "ready"}
        for who in ("engineer", "observer")
    ]
    report = f"PASS hosted-tools standing lead: {GRANTED}\nPASS hosted-tools worker engineer: {GRANTED}\n"
    with pytest.raises(ValueError, match="ungranted worker"):
        check_doctor(roster, report)
    check_doctor(roster, report + f"PASS hosted-tools worker observer: {UNGRANTED}\n")


def test_worker_sends_parallel_requests_and_records_only_safe_fields():
    # Hold every request at the server until all six are in flight. This checks
    # the actual client concurrency without claiming to emulate LiteLLM.
    arrived = Barrier(scenario.COUNT, timeout=10)
    lock = Lock()
    seen: list[tuple[str, str | None, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_: Any) -> None:
            pass

        def do_POST(self) -> None:
            published = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            with lock:
                admitted = len(seen) < 2
                seen.append((self.path, self.headers.get("Authorization"), published))
            arrived.wait()
            self.send_response(200 if admitted else 400)
            if admitted:
                self.send_header("x-litellm-response-cost", "0.01")
            self.end_headers()
            body = (
                {"choices": [{"message": {"content": "fruit tool fruit not-a-label"}}]}
                if admitted
                else {
                    "error": {
                        "type": "budget_exceeded",
                        "message": "never persist this",
                    }
                }
            )
            self.wfile.write(json.dumps(body).encode())

    dataset = json.loads((scenario.FIXTURE / "dataset.json").read_bytes())
    payload = scenario.task(dataset)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            gateway = worker.Gateway(
                f"http://127.0.0.1:{server.server_port}/v1", "fixture"
            )
            rows = worker.batch(gateway, payload, scenario.COUNT)
        finally:
            server.shutdown()
            thread.join()
    assert (
        seen == [("/v1/chat/completions", "Bearer fixture", payload)] * scenario.COUNT
    )
    accepted, cost = scenario.batch_result(rows, Decimal("0.01"))
    assert cost == Decimal("0.02")
    assert all(
        row["labels"] == ["fruit", "tool", "fruit", "invalid"] for row in accepted
    )
    assert "never persist this" not in json.dumps(rows)
