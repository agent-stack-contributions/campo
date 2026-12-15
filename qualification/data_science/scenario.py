"""Check the Data Science and Research Teams story end to end.

The scenario only drives the host side: it applies one sandbox, hires the three
qualification workers, and asks each of them to run the checks the acceptance
steps describe. Every check runs inside the worker that owns it, so this file
never needs a credential. The last step renders two sandboxes with the
repository's own renderers and compares them.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Protocol, cast

import yaml

from control_plane import run_record
from qualification.data_science import render

FIXTURE = Path(__file__).resolve().parents[2] / "tests/fixtures/data_science"
DEFAULT = FIXTURE / "default.yml"
PROJECT = FIXTURE / "project"
DATASET = FIXTURE / "inputs" / "dataset.json"
RESEARCHER = "research-scout"
SCIENTIST = "training-engineer"
REVIEWER = "replay-reviewer"
ROLES = (RESEARCHER, SCIENTIST, REVIEWER)
ROLE_POOL = {RESEARCHER: "researcher", SCIENTIST: "data-science", REVIEWER: "review"}
ZONES = {RESEARCHER: "research", SCIENTIST: "private", REVIEWER: "private"}
STREAMS = ("pyproject.toml", "train.py")
PRIVATE = (SCIENTIST, REVIEWER)
GROUP = "cpu"
TRAIN = ["uv", "run", "--frozen", "python", "train.py"]
SCHEMA_VERSION = 2
TOLERANCE = 0.01
QUEUED = "Queued"
DONE = "Success"
FAILED = {"Failed", "Killed", "Stashed"}
SHA256 = re.compile(r"[a-f0-9]{64}")
COMMIT = re.compile(r"[a-f0-9]{40}")
POLL_SECONDS = 5
WAIT_SECONDS = 900
#: A public fetch answers with a redirect or a 200; anything else is not success.
OK = range(200, 400)


class QualificationError(ValueError):
    """A check failed; the diagnostic is safe to show the operator."""


class Backend(Protocol):
    """What the scenario needs from a sandbox, native or fake."""

    def apply(self, evidence: Path) -> None: ...

    def doctor(self) -> None: ...

    def hire(self) -> list[dict[str, Any]]: ...

    def restart_queue(self) -> None: ...

    def worker(self, identity: str, operation: str, **fields: Any) -> Any: ...


def require(condition: bool, message: str) -> None:
    if not condition:
        raise QualificationError(message)


def save(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")


def shared_config(source: Path, evidence: Path) -> Path:
    """Rewrite one configuration with the two host folders the sandbox shares.

    The fixture names `inputs` next to itself, and an applied sandbox also needs a
    writable outputs folder outside the Campo sandbox state directory. The harness
    points both keys at real paths and keeps the operator's file untouched.
    """
    raw = yaml.safe_load(source.read_text(encoding="utf-8"))
    outputs = evidence / "outputs"
    outputs.mkdir(mode=0o700, exist_ok=True)
    raw["files"] = {"inputs": str(FIXTURE / "inputs"), "outputs": str(outputs)}
    path = evidence / "sandbox.yml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return path


def declared(fixture: dict[str, Any]) -> None:
    """Step 1: the fixture asks for the research zone, tracking and the queue."""
    require(
        fixture["network_zones"]["research"]["roles"] == [ROLE_POOL[RESEARCHER]],
        "The fixture has to place the researcher in the research zone.",
    )
    require(fixture["experiments"]["mlflow"] is True, "The fixture has to track.")
    require(fixture["compute"]["queue"] is True, "The fixture has to queue jobs.")
    require(DATASET.is_file(), "The fixture needs a dataset in the shared inputs.")
    require((PROJECT / "train.py").is_file(), "The fixture needs a training script.")


def hire(backend: Backend) -> dict[str, dict[str, Any]]:
    """Step 1: the three workers exist, are idle, and run as their own user."""
    rows = backend.hire()
    found = {row["identity"]: row for row in rows if row["identity"] in ROLES}
    require(
        set(found) == set(ROLES),
        "The sandbox has to staff the researcher, the data scientist and the reviewer.",
    )
    seen: set[int] = set()
    for name, row in found.items():
        require(row["role"] == ROLE_POOL[name], f"{name} holds the wrong role pool.")
        require(row["state"] == "ready", f"{name} is not ready to take work.")
        facts = backend.worker(name, "identity")
        uid = int(facts["uid"])
        require(uid > 0 and uid not in seen, f"{name} does not run as its own user.")
        require(int(facts["uid"]) == uid, "A worker changed user mid-run.")
        seen.add(uid)
        row["uid"] = uid
    return found


def research(
    backend: Backend, rows: dict[str, dict[str, Any]], route: str, issue: str
) -> dict[str, Any]:
    """Step 2: what a research worker may do, and what it must not see."""
    facts = backend.worker(RESEARCHER, "research", route=route, issue=issue)
    require(
        facts["uid"] == rows[RESEARCHER]["uid"],
        "The research check ran as another user.",
    )
    require(
        facts["public_status"] in OK,
        "A research worker has to reach a public HTTPS site.",
    )
    require(facts["inputs_absent"], "A research worker must not see the shared inputs.")
    require(facts["knowledge_absent"], "A research worker must not see the vault.")
    require(facts["staging_write"], "A research worker has to write to staging.")
    require(
        facts["model_status"] is not None,
        "The model route has to answer through the relay.",
    )
    require(
        facts["comment_status"] in OK,
        "A research worker has to reach Paperclip through the relay.",
    )
    return cast("dict[str, Any]", facts)


def private(
    backend: Backend, rows: dict[str, dict[str, Any]], route: str
) -> dict[str, Any]:
    """Step 3: what a private worker may do, and what it must not reach."""
    answers: dict[str, Any] = {}
    for name in PRIVATE:
        facts = backend.worker(name, "private", route=route)
        require(facts["uid"] == rows[name]["uid"], f"{name} ran as another user.")
        require(facts["public_denied"], f"{name} reached a public HTTPS site.")
        require(facts["dns_denied"], f"{name} resolved a public name.")
        require(facts["inputs_read"], f"{name} cannot read the shared inputs.")
        require(facts["staging_read"], f"{name} cannot read staging.")
        require(facts["staging_denied"], f"{name} wrote to staging.")
        require(
            facts["model_status"] is not None, f"{name} cannot reach the model route."
        )
        require(
            facts["package_status"] is not None,
            f"{name} cannot reach the package proxy.",
        )
        answers[name] = facts
    return answers


def prepare(backend: Backend, files: dict[str, str], remote: str) -> dict[str, Any]:
    """Step 4, first half: the data scientist locks a project and commits it."""
    facts = backend.worker(SCIENTIST, "prepare", files=files, remote=remote)
    require(
        bool(SHA256.fullmatch(facts["lock_sha256"])),
        "The data scientist has to hash the lock file it committed.",
    )
    require(
        bool(COMMIT.fullmatch(facts["commit"])),
        "The lock file has to be committed to the sandbox forge.",
    )
    return cast("dict[str, Any]", facts)


def task_state(backend: Backend, identity: str, job: int) -> str:
    """The queue's own report for one task."""
    state = backend.worker(identity, "queue")
    require(str(job) in state, "The queue lost a task it accepted.")
    return str(state[str(job)]["status"])


def wait(backend: Backend, identity: str, job: int) -> None:
    """Wait until one queued task finishes, and refuse a failed one early."""
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        state = task_state(backend, identity, job)
        if state == DONE:
            return
        require(state not in FAILED, "A queued job did not finish.")
        require(time.monotonic() < deadline, "A queued job did not finish in time.")
        time.sleep(POLL_SECONDS)


def matches(original: dict[str, Any], replayed: dict[str, Any]) -> bool:
    """Whether a replay has the shape of a record and matches the metrics.

    The comparison refuses a record the schema rejects, so a replay that lost a
    required key counts as a mismatch instead of crashing the scenario.
    """
    try:
        return run_record.compare_replay(original, replayed)
    except ValueError:
        return False


def build_record(facts: dict[str, Any], files: dict[str, str]) -> dict[str, Any]:
    """Step 6: one v2 run record for a finished training job.

    The v2 schema names the commit, the lock file, the command, the queue slot, the
    tracking run and one digest of the step output. It has no key for the
    interpreter version, so the runner reports that version in the evidence.
    Every identity here is what the finished job reports, so a replay that ran a
    different commit cannot be recorded as the commit of the original run.
    """
    environment = {
        "commit": str(facts["commit"]),
        "lock_sha256": str(facts["lock_sha256"]),
        "command": TRAIN,
        "queue": {"system": "pueue", "group": GROUP, "task_id": int(facts["job_id"])},
        "tracking": {
            "system": "mlflow",
            "experiment_id": facts["experiment_id"],
            "run_id": facts["run_id"],
        },
        "wall_seconds": float(facts["wall_seconds"]),
        # Run ids and elapsed time differ per run, so the record says so and the
        # replay compares metrics within a tolerance instead of exact bytes.
        "nondeterministic": True,
    }
    provenance = run_record.Provenance(
        uses_llm=False,
        definition_sha256=run_record.hash_json({"files": files, "command": TRAIN}),
        definition_version="data-science-v1",
        input_sha256=run_record.hash_bytes(DATASET.read_bytes()),
        output_sha256=str(facts["output_sha256"]),
    )
    replay = {
        "mode": "metrics",
        "metrics": {
            name: {"value": value, "abs_tolerance": TOLERANCE}
            for name, value in facts["metrics"].items()
        },
    }
    try:
        return run_record.build_run_record(
            provenance,
            output_path=facts["output_path"],
            replay=replay,
            environment=environment,
        )
    except ValueError as invalid:
        # The builder checks the record against the repository schema, so a value
        # the server reported here still cannot leave a record no reader can parse.
        raise QualificationError(
            f"The run record does not match the repository schema: {invalid}"
        ) from invalid


def train(
    backend: Backend, prepared: dict[str, Any], files: dict[str, str]
) -> dict[str, Any]:
    """Step 4: submit the training job and read what the server recorded."""
    job = int(backend.worker(SCIENTIST, "submit")["job_id"])
    wait(backend, SCIENTIST, job)
    facts = backend.worker(SCIENTIST, "training")
    require(facts["lock_sha256"] == prepared["lock_sha256"], "The lock file changed.")
    require(
        facts["output_path"].startswith("/opt/files/outputs/"),
        "The step output has to sit in the worker's own outputs folder.",
    )
    require(
        bool(SHA256.fullmatch(facts["output_sha256"])),
        "The worker has to hash the artifact it fetched back from the server.",
    )
    require(
        len(str(facts["run_id"])) == 32,
        "The tracking server has to report a run id.",
    )
    require(
        facts["on_volume"],
        "The artifact has to live on the tracking server's volume, not the worker.",
    )
    require(
        int(facts["python_version"].split(".")[0]) >= 3,
        "The runner has to report a Python version.",
    )
    return {
        "job_id": job,
        "python_version": facts["python_version"],
        "record": build_record({**facts, "job_id": job}, files),
    }


def persistence(backend: Backend) -> None:
    """Step 5: a second job waits, survives a queue restart, and then runs."""
    hold = int(backend.worker(SCIENTIST, "hold")["job_id"])
    second = int(backend.worker(SCIENTIST, "submit")["job_id"])
    require(
        task_state(backend, SCIENTIST, second) == QUEUED,
        "A second job has to wait while the first one runs.",
    )
    backend.restart_queue()
    wait(backend, SCIENTIST, second)
    print(f"Queued job {second} waited behind job {hold} and finished after restart.")


def replay(  # noqa: PLR0913 -- the queue, the record and the replay identity
    backend: Backend,
    prepared: dict[str, Any],
    original: dict[str, Any],
    files: dict[str, str],
    remote: str,
    version: str,
) -> dict[str, Any]:
    """Step 7: the reviewer replays the run and the comparison holds.

    The replay is checked against the record, not against the worker that wrote
    it. The commit and the lock file come from the record, and the replayed
    record carries what the replayed job really ran, so a replay of another
    commit fails instead of borrowing the identity of the original run.
    """
    recorded = original["environment"]
    require(
        prepared["lock_sha256"] == recorded["lock_sha256"],
        "The record has to name the lock file the worker prepared.",
    )
    require(
        prepared["commit"] == recorded["commit"],
        "The record has to name the commit the worker prepared.",
    )
    facts = backend.worker(REVIEWER, "replay", remote=remote)
    require(facts["synced"], "The reviewer has to sync the frozen lock file.")
    require(
        facts["commit"] == recorded["commit"],
        "The reviewer has to sync the commit the record names.",
    )
    require(
        facts["lock_sha256"] == recorded["lock_sha256"],
        "The reviewer has to verify the lock file the record names.",
    )
    wait(backend, REVIEWER, int(facts["job_id"]))
    logged = backend.worker(REVIEWER, "training", project="replay")
    require(
        logged["lock_sha256"] == recorded["lock_sha256"],
        "The replayed job changed the lock file.",
    )
    require(
        logged["commit"] == recorded["commit"],
        "The replayed job ran a commit the record does not name.",
    )
    require(
        logged["python_version"] == version,
        "The replay has to run the interpreter version of the original run.",
    )
    require(
        facts["flipped_sha256"] != recorded["lock_sha256"],
        "A flipped lock file byte has to hash differently.",
    )
    replayed = build_record({**logged, "job_id": facts["job_id"]}, files)
    require(
        matches(original, replayed),
        "The reviewer replay has to match the recorded run.",
    )
    tampered = json.loads(json.dumps(replayed))
    tampered["environment"]["lock_sha256"] = facts["flipped_sha256"]
    require(
        not matches(original, tampered),
        "A flipped lock file byte has to fail the comparison.",
    )
    return {
        "commit": str(recorded["commit"]),
        "lock_sha256": str(recorded["lock_sha256"]),
        "python_version": str(logged["python_version"]),
    }


def regression(fixture: dict[str, Any], workspace: Path) -> dict[str, str]:
    """Step 8: leaving the new settings out still renders a default sandbox."""
    root, private_root = workspace / "root", workspace / "private"
    plain = render.rendered(
        render.load(DEFAULT), root / "plain", private_root / "plain", repo=render.REPO
    )
    without = render.rendered(
        render.strip(fixture),
        root / "without",
        private_root / "without",
        repo=render.REPO,
    )
    configured = render.rendered(
        fixture, root / "configured", private_root / "configured", repo=render.REPO
    )
    require(
        without == plain,
        "Removing the new settings has to render the default sandbox.",
    )
    require(
        without["rules"] == render.DEFAULT_RULES.read_text(encoding="utf-8"),
        "The default firewall body no longer matches the committed snapshot.",
    )
    require(
        configured["rules"] != without["rules"],
        "The new settings have to change the firewall body.",
    )
    return {
        "rules_sha256": without["rules_sha256"],
        "compose_sha256": without["compose_sha256"],
        "configured_rules_sha256": configured["rules_sha256"],
    }


def run(
    backend: Backend, facts: dict[str, str], evidence: Path, workspace: Path
) -> None:
    """Run every acceptance step in order and leave one evidence file behind.

    `facts` carries the three public values the sandbox cannot read by itself:
    the model route to probe, the forge repository holding the lock file, and the
    Paperclip issue the relay check reports to.
    """
    fixture = render.load(FIXTURE / "sandbox.yml")
    files = {name: (PROJECT / name).read_text(encoding="utf-8") for name in STREAMS}
    declared(fixture)
    backend.apply(evidence)
    backend.doctor()
    rows = hire(backend)
    research_facts = research(backend, rows, facts["route"], facts["issue"])
    private_facts = private(backend, rows, facts["route"])
    prepared = prepare(backend, files, facts["remote"])
    trained = train(backend, prepared, files)
    save(evidence / "original-run-record.json", trained["record"])
    require(
        trained["record"]["schema_version"] == SCHEMA_VERSION,
        "The record has to be a v2 record.",
    )
    persistence(backend)
    replayed = replay(
        backend,
        prepared,
        trained["record"],
        files,
        facts["remote"],
        str(trained["python_version"]),
    )
    rendered = regression(fixture, workspace)
    save(
        evidence / "result.json",
        {
            "hire": "pass",
            "research": dict(research_facts),
            "private": private_facts,
            "queue": "pass",
            "run_record": "pass",
            "python_version": trained["python_version"],
            "replay": {
                "status": "pass",
                "commit": replayed["commit"],
                "python_version": replayed["python_version"],
            },
            "regression": rendered,
        },
    )
    print("The reviewer replayed the run and matched the recorded metrics.")
