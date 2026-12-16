"""Check the data science qualification without a live sandbox.

The fake backend answers every operation the scenario asks for, so each
acceptance guard can be exercised on its own. A few tests use the repository's
real renderers and run-record code, and a real HTTP route, instead.
"""

import http.server
import json
import socket
import stat
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

from control_plane import run_record
from control_plane.sandbox import settings
from qualification.data_science import probes, render, scenario, worker

FIXTURE = scenario.FIXTURE
LOCK = "c" * 64
FLIPPED = "b" * 64
COMMIT = "d" * 40
RUN_ID = "e" * 32
ROUTE = "http://192.168.5.2:18768"
REMOTE = "http://forgejo:3000/campo-team/qualification-data-science.git"
ISSUE = "b861483b-5fd5-4e36-aaaf-32fc4d3a77d8"
FACTS = {"route": ROUTE, "remote": REMOTE, "issue": ISSUE}
UIDS = {scenario.RESEARCHER: 11000, scenario.SCIENTIST: 11001, scenario.REVIEWER: 11002}
METRICS = {"accuracy": 1.0, "intercept": 1.0}
PASSWORD = "qualification-tracking-password"  # noqa: S105 -- a test value


def facts(operation: str) -> dict[str, Any]:
    """The default answer of one worker operation."""
    answers: dict[str, dict[str, Any]] = {
        "research": {
            "uid": UIDS[scenario.RESEARCHER],
            "user": scenario.RESEARCHER,
            "public_status": 200,
            "inputs_absent": True,
            "knowledge_absent": True,
            "staging_write": True,
            "model_status": 200,
            "comment_status": 201,
        },
        "private": {
            "uid": UIDS[scenario.SCIENTIST],
            "public_denied": True,
            "dns_denied": True,
            "inputs_read": True,
            "staging_read": True,
            "staging_denied": True,
            "model_status": 200,
            "package_status": 200,
        },
        "prepare": {
            "uid": UIDS[scenario.SCIENTIST],
            "lock_sha256": LOCK,
            "commit": COMMIT,
            "python_version": "3.12.13",
        },
        "training": {
            "uid": UIDS[scenario.SCIENTIST],
            "lock_sha256": LOCK,
            "commit": COMMIT,
            "metrics": dict(METRICS),
            "experiment_id": "1",
            "run_id": RUN_ID,
            "output_path": "/opt/files/outputs/slot-11001/artifact.json",
            "output_sha256": "f" * 64,
            "artifact_uri": "file:///data/artifacts/1/"
            + RUN_ID
            + "/artifacts/model.json",
            "on_volume": True,
            "python_version": "3.12.13",
            "wall_seconds": 1.5,
        },
        "replay": {
            "uid": UIDS[scenario.REVIEWER],
            "synced": True,
            "job_id": 3,
            "commit": COMMIT,
            "lock_sha256": LOCK,
            "flipped_sha256": FLIPPED,
        },
    }
    return answers[operation]


class Backend:
    """A fake sandbox that keeps its own queue."""

    def __init__(self, **holes: Any) -> None:
        self.operations: list[str] = []
        self.holes = holes
        self.jobs: dict[int, str] = {}
        self.training_calls = 0

    def apply(self, evidence: Path) -> None:
        self.operations.append("apply")
        self.config = scenario.shared_config(FIXTURE / "sandbox.yml", evidence)

    def doctor(self) -> None:
        self.operations.append("doctor")

    def restart_queue(self) -> None:
        self.operations.append("restart")
        for job, state in list(self.jobs.items()):
            if state != "Queued":
                continue
            if self.holes.get("restart_loses"):
                del self.jobs[job]
            else:
                self.jobs[job] = "Success"

    def hire(self) -> list[dict[str, Any]]:
        self.operations.append("hire")
        rows = [
            {"identity": name, "role": scenario.ROLE_POOL[name], "state": "ready"}
            for name in scenario.ROLES
        ]
        for row in rows:
            row.update(self.holes.get("hire", {}).get(row["identity"], {}))
        return rows

    def worker(self, identity: str, operation: str, **fields: Any) -> Any:
        self.operations.append(f"{identity}/{operation}")
        if operation == "identity":
            return {"uid": UIDS[identity], "user": identity} | self.holes.get(
                "identity", {}
            )
        if operation in ("hold", "submit"):
            job = len(self.jobs) + 1
            busy = "Running" in self.jobs.values()
            queued = busy and not self.holes.get("never_queues")
            self.jobs[job] = "Queued" if queued else "Success"
            self.jobs.setdefault(0, "Running")
            return {"uid": UIDS[identity], "job_id": job}
        if operation == "queue":
            return {
                str(job): {"status": state, "group": scenario.GROUP}
                for job, state in self.jobs.items()
            }
        answer = facts(operation) | self.holes.get(operation, {})
        answer["uid"] = UIDS[identity]
        if operation == "training":
            self.training_calls += 1
            series = list(self.holes.get("metrics", [METRICS]))
            answer["job_id"] = max(self.jobs)
            answer["metrics"] = dict(series[min(self.training_calls, len(series)) - 1])
        return answer


def load_fixture() -> dict[str, Any]:
    return render.load(FIXTURE / "sandbox.yml")


def run(backend: Backend, tmp_path: Path) -> Path:
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    scenario.run(backend, FACTS, evidence, tmp_path / "workspace")
    return evidence


def test_shared_config_points_both_folders_at_real_paths(tmp_path: Path) -> None:
    path = scenario.shared_config(FIXTURE / "sandbox.yml", tmp_path)
    written = render.load(path)
    assert written["files"]["inputs"] == str(FIXTURE / "inputs")
    assert written["files"]["outputs"] == str(tmp_path / "outputs")
    assert written["network_zones"]["research"]["roles"] == ["researcher"]


def test_fixture_declares_the_new_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "host_settings", lambda: {"connections": {}})
    config = load_fixture()
    assert config["network_zones"]["research"]["roles"] == ["researcher"]
    assert config["network_zones"]["research"]["git_host"] is False
    assert config["experiments"]["mlflow"] is True
    assert config["compute"] == {"queue": True, "cpu_limits": True}
    assert [peer["id"] for peer in config["organization"]["peers"]] == list(
        scenario.ROLES
    )
    assert [peer["role"] for peer in config["organization"]["peers"]] == [
        scenario.ROLE_POOL[name] for name in scenario.ROLES
    ]


def test_scenario_runs_every_step_and_writes_one_record(tmp_path: Path) -> None:
    backend = Backend()
    evidence = run(backend, tmp_path)
    result = json.loads((evidence / "result.json").read_bytes())
    record = json.loads((evidence / "original-run-record.json").read_bytes())
    assert backend.operations[:3] == ["apply", "doctor", "hire"]
    assert result["hire"] == "pass"
    assert result["python_version"].startswith("3.")
    replay = result["replay"]
    assert replay["status"] == "pass"
    assert replay["commit"] == record["environment"]["commit"]
    assert replay["python_version"] == result["python_version"]
    assert (
        result["regression"]["rules_sha256"]
        != result["regression"]["configured_rules_sha256"]
    )
    assert record["schema_version"] == 2
    assert record["output_path"] == "/opt/files/outputs/slot-11001/artifact.json"
    assert record["environment"]["nondeterministic"] is True
    assert record["provenance"]["output_sha256"] == "f" * 64
    assert "python_version" not in record["environment"]
    assert record["environment"]["lock_sha256"] == LOCK
    assert record["environment"]["queue"] == {
        "system": "pueue",
        "group": scenario.GROUP,
        "task_id": 1,
    }
    assert record["environment"]["tracking"]["run_id"] == RUN_ID
    run_record.validate_run_record(record)


def test_research_worker_may_not_see_the_shared_inputs(tmp_path: Path) -> None:
    with pytest.raises(scenario.QualificationError, match="inputs"):
        run(Backend(research={"inputs_absent": False}), tmp_path)


def test_private_worker_may_not_write_staging(tmp_path: Path) -> None:
    with pytest.raises(scenario.QualificationError, match="staging"):
        run(Backend(private={"staging_denied": False}), tmp_path)


def test_artifact_has_to_live_on_the_tracking_volume(tmp_path: Path) -> None:
    with pytest.raises(scenario.QualificationError, match="volume"):
        run(Backend(training={"on_volume": False}), tmp_path)


def test_job_result_has_to_sit_in_the_workers_outputs(tmp_path: Path) -> None:
    outside = str(tmp_path / "artifact.json")
    with pytest.raises(scenario.QualificationError, match="outputs folder"):
        run(Backend(training={"output_path": outside}), tmp_path)


def test_worker_has_to_run_as_its_own_user(tmp_path: Path) -> None:
    with pytest.raises(scenario.QualificationError, match="own user"):
        run(Backend(identity={"uid": 0}), tmp_path)


def test_second_job_has_to_wait_for_the_first(tmp_path: Path) -> None:
    with pytest.raises(scenario.QualificationError, match="wait"):
        run(Backend(never_queues=True), tmp_path)


def test_replay_has_to_match_the_recorded_metrics(tmp_path: Path) -> None:
    backend = Backend(metrics=[METRICS, {"accuracy": 0.5, "intercept": 1.0}])
    with pytest.raises(scenario.QualificationError, match="match"):
        run(backend, tmp_path)


def test_flipped_lock_byte_has_to_fail_the_comparison(tmp_path: Path) -> None:
    with pytest.raises(scenario.QualificationError, match="flipped"):
        run(Backend(replay={"flipped_sha256": LOCK}), tmp_path)


def test_regression_refuses_a_renderer_that_ignores_the_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = {"rules": "a", "compose": "b", "rules_sha256": "c", "compose_sha256": "d"}
    monkeypatch.setattr(render, "rendered", lambda *args, **kwargs: plain)
    with pytest.raises(scenario.QualificationError, match="firewall"):
        scenario.regression(load_fixture(), tmp_path)


def test_stripping_the_new_settings_renders_the_default_sandbox(tmp_path: Path) -> None:
    workspace = tmp_path
    without = render.rendered(
        render.strip(load_fixture()),
        workspace / "without-root",
        workspace / "without-private",
        repo=render.REPO,
    )
    plain = render.rendered(
        render.load(scenario.DEFAULT),
        workspace / "plain-root",
        workspace / "plain-private",
        repo=render.REPO,
    )
    assert without == plain
    assert without["rules"] == render.DEFAULT_RULES.read_text(encoding="utf-8")


def test_worker_hashes_a_flipped_lock_byte_differently(tmp_path: Path) -> None:
    lock = tmp_path / "uv.lock"
    lock.write_text("version = 1\n", encoding="utf-8")
    assert worker.digest(lock) != worker.flipped(lock)
    assert worker.digest(lock) == worker.digest(lock)


GUARDED: list[tuple[str, dict[str, Any]]] = [
    ("research", {"inputs_absent": False}),
    ("research", {"knowledge_absent": False}),
    ("research", {"model_status": None}),
    ("research", {"public_status": 503}),
    ("research", {"staging_write": False}),
    ("research", {"comment_status": None}),
    ("private", {"dns_denied": False}),
    ("private", {"inputs_read": False}),
    ("private", {"model_status": None}),
    ("private", {"package_status": None}),
    ("private", {"public_denied": False}),
    ("private", {"staging_denied": False}),
    ("private", {"staging_read": False}),
    ("identity", {"uid": UIDS[scenario.SCIENTIST]}),
    ("hire", {scenario.REVIEWER: {"role": "researcher"}}),
    ("hire", {scenario.REVIEWER: {"state": "starting"}}),
    ("prepare", {"lock_sha256": "not-a-hash"}),
    ("prepare", {"commit": "not-a-commit"}),
    ("training", {"commit": "a" * 40}),
    ("training", {"lock_sha256": "a" * 64}),
    ("training", {"on_volume": False}),
    ("training", {"output_path": "/opt/files/staging/artifact.json"}),
    ("training", {"output_sha256": "not-a-hash"}),
    ("training", {"run_id": "short"}),
    ("training", {"python_version": "2.7.18"}),
    ("replay", {"synced": False}),
    ("replay", {"commit": "a" * 40}),
    ("replay", {"lock_sha256": "a" * 64}),
    ("replay", {"flipped_sha256": LOCK}),
]


@pytest.mark.parametrize(
    ("operation", "hole"),
    GUARDED,
    ids=[f"{operation}-{next(iter(hole))}" for operation, hole in GUARDED],
)
def test_each_guard_rejects_one_worker_fact_that_stops_holding(
    tmp_path: Path, operation: str, hole: dict[str, Any]
) -> None:
    """Flip a single fact of a single worker and the suite has to fail."""
    with pytest.raises(scenario.QualificationError):
        run(Backend(**{operation: hole}), tmp_path)


def test_a_restart_may_not_lose_a_queued_job(tmp_path: Path) -> None:
    """Step 5 asks the queue to survive its own restart, not to forget the task."""
    with pytest.raises(scenario.QualificationError, match="lost"):
        run(Backend(restart_loses=True), tmp_path)


def test_a_record_the_schema_rejects_is_a_qualification_failure(tmp_path: Path) -> None:
    """Step 6: a record no reader can parse fails the run with a plain message."""
    backend = Backend(metrics=[{"accuracy": float("nan"), "intercept": 1.0}])
    with pytest.raises(scenario.QualificationError, match="repository schema"):
        run(backend, tmp_path)


def test_no_queue_argv_carries_the_tracking_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The queue keeps every task, so the password must never reach the queue.

    Record the argv the worker hands to `pueue add` and require that the tracking
    password is not in it, that no second attempt carries it either, and that the
    job's own file holds it instead.
    """
    queued = tmp_path / "queued-11001"
    calls: list[list[str]] = []

    def record(args: list[str], **_: Any) -> tuple[bool, str]:
        calls.append([str(part) for part in args])
        return True, "Task id 7 added"

    monkeypatch.setattr(worker, "QUEUED", queued)
    monkeypatch.setattr(worker, "attempt", record)
    for key in worker.TRACKING:
        monkeypatch.delenv(key, raising=False)
    profile_env = {
        "MLFLOW_TRACKING_URI": "http://mlflow:5000",
        "MLFLOW_TRACKING_USERNAME": scenario.SCIENTIST,
        "MLFLOW_TRACKING_PASSWORD": PASSWORD,
    }

    assert worker.add(scenario.TRAIN, tmp_path, profile_env)["job_id"] == 7
    assert len(calls) == 1, "The handover must not need a second attempt."
    argv = calls[0]
    assert all(PASSWORD not in part for part in argv), "The password reached the queue."
    assert not any("MLFLOW" in part for part in argv), "A credential reached the queue."
    # Only the frozen environment path travels on the command line; nothing that
    # names a tracking variable does.
    assert [part for part in argv if part.startswith("--env=")] == [
        f"--env=UV_PROJECT_ENVIRONMENT={queued / 'venv'}"
    ]
    assert str(queued / worker.ENV_FILE) in " ".join(argv)
    assert argv[-1] == str(queued)
    assert argv[-1 - len(scenario.TRAIN) : -1] == scenario.TRAIN
    handed = queued / worker.ENV_FILE
    assert PASSWORD in handed.read_text(encoding="utf-8")
    assert stat.S_IMODE(handed.stat().st_mode) == worker.FILE_MODE
    assert worker.FILE_MODE & 0o007 == 0, "The job file must not be world readable."
    assert worker.FILE_MODE & 0o040, "The queue user has to read the job file."
    assert stat.S_IMODE(queued.stat().st_mode) in (0o2770, 0o770)
    assert worker.QUEUE_GID > 0


def test_the_wrapped_job_reads_the_credentials_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wrapper hands the file's values to the job the queue user runs.

    The job runs as another user, so this test runs the same shell wrapper the
    queue runs and requires the tracking user to arrive in the job's environment.
    """
    queued = tmp_path / "queued-11001"
    queued.mkdir(parents=True)
    written = queued / worker.ENV_FILE
    written.write_text(f"MLFLOW_TRACKING_USERNAME={PASSWORD}\n", encoding="utf-8")
    monkeypatch.setattr(worker, "QUEUED", queued)
    inner = ["sh", "-c", 'printf %s "$MLFLOW_TRACKING_USERNAME"']
    wrapper = worker.job(inner)
    monkeypatch.setattr(worker, "QUEUED", queued)
    # The wrapper is built by this module; no shell and no operator input.
    job = subprocess.run(  # noqa: S603 -- the module's own wrapper
        wrapper, capture_output=True, text=True, check=True
    )
    assert job.stdout == PASSWORD
    assert wrapper[wrapper.index("-c") + 1].startswith("set -a; . ")
    assert wrapper[-1] == str(queued)
    assert wrapper[4:-1] == inner


def test_a_replayed_record_names_the_commit_the_job_ran() -> None:
    """A record takes its identity from the finished job, never from prepare."""
    ran = {**facts("training"), "job_id": 3, "commit": "1" * 40}
    record = scenario.build_record(ran, {"steps.jsonl": "one step"})
    assert record["environment"]["commit"] == "1" * 40
    assert record["environment"]["lock_sha256"] == LOCK


def test_a_replay_of_another_commit_fails_the_comparison() -> None:
    """Rewriting the replay's commit cannot make it look like the original."""
    steps = {"steps.jsonl": "one step"}
    original = scenario.build_record({**facts("training"), "job_id": 3}, steps)
    other = scenario.build_record(
        {**facts("training"), "job_id": 3, "commit": "1" * 40}, steps
    )
    assert other["environment"]["commit"] == "1" * 40
    assert run_record.compare_replay(original, other) is False


def serve(status: int) -> tuple[str, http.server.ThreadingHTTPServer]:
    """One reachable HTTP route that answers with a fixed status."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # the name the standard library calls
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            """Keep the test output quiet."""

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}/", server


def test_an_intercepting_page_is_not_a_firewall_denial() -> None:
    """A 403 is an answer from a route, so it cannot stand in for a denial."""
    route, server = serve(403)
    try:
        assert probes.reachable(route) == 403
        denied, value = probes.allowed(lambda: probes.answer(route))
        assert denied is False
        assert value == 403
    finally:
        server.shutdown()


def test_a_closed_port_is_a_firewall_denial() -> None:
    """A connection that never landed is the denial the private worker shows."""
    spare = socket.socket()
    spare.bind(("127.0.0.1", 0))
    route = f"http://127.0.0.1:{spare.getsockname()[1]}/"
    spare.close()
    assert probes.reachable(route) is None
    denied, value = probes.allowed(lambda: probes.answer(route))
    assert denied is True
    assert value is None
