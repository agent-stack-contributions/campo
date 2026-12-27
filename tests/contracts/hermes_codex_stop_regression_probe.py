import contextlib
import importlib
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

# The contract runs in Hermes' image, which includes psutil but no stub package.
import psutil  # type: ignore[import-untyped]

if len(sys.argv) != 4:
    raise SystemExit("usage: probe.py HERMES_SOURCE WORK_DIR CASE")
source = Path(sys.argv[1]).resolve()
case = sys.argv[3]
sys.path.insert(0, str(source))
runtime = importlib.import_module("agent.codex_runtime")
CodexAppServerSession = importlib.import_module(
    "agent.transports.codex_app_server_session"
).CodexAppServerSession

ROOT = Path(sys.argv[2]).resolve()
ROOT.mkdir(parents=True, exist_ok=True)
FAKE = Path(__file__).with_name("hermes_codex_stop_regression_codex.py")
WORK = ROOT / "contract-work"
WORK.mkdir(exist_ok=True)
SESSIONS: list[Any] = []
PIDS: set[int] = set()


def wait_for(path, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        time.sleep(0.02)
    raise AssertionError("missing " + str(path))


def wait_until(predicate, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition did not become true")


def alive(pid):
    try:
        process = psutil.Process(int(pid))
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except (psutil.Error, ValueError):
        return False


def remember_pid(pid):
    PIDS.add(int(pid))


def wait_gone(pid, timeout=8):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not alive(pid):
            return
        time.sleep(0.05)
    raise AssertionError(f"process {pid} survived")


def make_session(label, scenario, history_seed=None):
    home = ROOT / label
    home.mkdir(parents=True, exist_ok=True)
    (home / "scenario").write_text(scenario)
    session = CodexAppServerSession(
        cwd=str(WORK),
        codex_bin=str(FAKE),
        codex_home=str(home),
        history_seed=history_seed,
    )
    original_run_turn = session.run_turn

    def bounded_run_turn(*args, **kwargs):
        kwargs.setdefault("turn_timeout", 3)
        return original_run_turn(*args, **kwargs)

    session.run_turn = bounded_run_turn
    SESSIONS.append(session)
    return session


def run_turn(session, **kwargs):
    return session.run_turn(
        user_input="go",
        model="dummy-model",
        reasoning_effort=None,
        service_tier=None,
        notification_poll_timeout=0.05,
        **kwargs,
    )


def late_child_case():
    session = make_session("late", "late")
    markers = ROOT / "late" / "markers"
    original_issue = session._issue_interrupt

    def delayed_issue(turn_id):
        # The fake app-server starts this child only after request_interrupt().
        wait_for(markers / "late-child.pid")
        original_issue(turn_id)

    session._issue_interrupt = delayed_issue
    session.ensure_started()
    result = []
    thread = threading.Thread(
        target=lambda: result.append(run_turn(session, turn_timeout=10)), daemon=True
    )
    thread.start()
    wait_until(lambda: session._active_turn_id is not None)
    session.request_interrupt()
    (markers / "release-late").write_text("go")
    thread.join(15)
    assert not thread.is_alive(), "late-child turn did not return"
    pid = wait_for(markers / "late-child.pid")
    remember_pid(pid)
    root_pid = wait_for(markers / "root.pid")
    wait_until(lambda: not alive(root_pid), timeout=5)
    session.close()
    wait_gone(pid)
    return {"case": case, "child_gone": True}


def deadline_child_case():
    session = make_session("deadline", "deadline")
    markers = ROOT / "deadline" / "markers"
    session.ensure_started()
    result = []
    thread = threading.Thread(
        target=lambda: result.append(run_turn(session, turn_timeout=0.4)), daemon=True
    )
    thread.start()
    pid = wait_for(markers / "deadline-child.pid")
    remember_pid(pid)
    thread.join(10)
    assert not thread.is_alive(), "deadline turn did not return"
    assert result
    assert result[0].interrupted
    assert result[0].should_retire
    root_pid = wait_for(markers / "root.pid")
    wait_until(lambda: not alive(root_pid), timeout=5)
    session.close()
    wait_gone(pid)
    return {"case": case, "child_gone": True}


class Agent:
    def __init__(self):
        self._codex_session = None
        self._codex_session_prompt = None
        self._interrupt_requested = False
        self._interrupt_message = None
        self.session_db = None
        self.session_id = "followup"
        self.model = "dummy-model"

    def clear_interrupt(self):
        self._interrupt_requested = False


def followup_case():
    # Keep the real runtime close path. Only lazy session construction and model /
    # transcript post-processing are replaced with deterministic test doubles.
    runtime.__dict__["_start_codex_thread"] = lambda agent: (
        agent._codex_session.ensure_started()
    )
    runtime.__dict__["_codex_wire_model"] = lambda *args: "dummy-model"
    runtime.__dict__["_codex_turn_effort"] = lambda *args: None
    runtime.__dict__["_codex_turn_service_tier"] = lambda *args: None
    runtime.__dict__["_transform_codex_reply"] = lambda agent, turn, turn_id: {
        "final_response": turn.final_text or "",
        "response_transformed": False,
        "pre_transform_response": turn.final_text or "",
    }
    runtime.__dict__["_persist_projected_messages"] = lambda *args: False
    runtime.__dict__["_store_codex_thread_id"] = lambda *args: None
    runtime.__dict__["_finish_codex_turn"] = lambda *args, **kwargs: {}

    def ensure_session(agent, messages):
        if agent._codex_session is None:
            seed = "prior-turn" if messages else None
            agent._codex_session = make_session("followup", "followup", seed)
            agent._codex_session_prompt = "dummy-prompt"

    runtime.__dict__["_ensure_codex_session"] = ensure_session
    agent = Agent()
    first = []

    def first_turn():
        first.append(
            runtime.run_codex_app_server_turn(
                agent,
                user_message="go",
                original_user_message="go",
                messages=[],
                effective_task_id="dummy",
            )
        )

    thread = threading.Thread(target=first_turn, daemon=True)
    thread.start()
    markers = ROOT / "followup" / "markers"
    wait_until(
        lambda: (
            agent._codex_session is not None
            and agent._codex_session._active_turn_id is not None
        )
    )
    child_pid = wait_for(markers / "followup-child.pid")
    remember_pid(child_pid)
    agent._interrupt_requested = True
    stopped_session = agent._codex_session
    assert stopped_session is not None
    stopped_session.request_interrupt()
    thread.join(15)
    assert not thread.is_alive(), "follow-up setup turn did not return"
    assert agent._codex_session is None, "interrupted turn kept its Codex session"
    wait_gone(child_pid)

    second = runtime.run_codex_app_server_turn(
        agent,
        user_message="next",
        original_user_message="next",
        messages=[{"role": "user", "content": "prior-turn"}],
        effective_task_id="dummy",
    )
    assert second["completed"] is True, second
    starts = [
        json.loads(line)
        for line in (markers / "thread-starts.jsonl").read_text().splitlines()
    ]
    assert len(starts) >= 2, starts
    assert starts[0]["thread"] != starts[1]["thread"], starts
    assert starts[0]["pid"] != starts[1]["pid"], starts
    assert "prior-turn" in starts[1]["params"].get("developerInstructions", ""), starts[
        1
    ]
    return {
        "case": case,
        "fresh_thread": True,
        "history_seeded": True,
        "stopped_child_gone": True,
    }


try:
    if case == "late":
        payload = late_child_case()
    elif case == "deadline":
        payload = deadline_child_case()
    elif case == "followup":
        payload = followup_case()
    else:
        raise AssertionError(case)
    print(json.dumps(payload))
finally:
    for session in SESSIONS:
        with contextlib.suppress(Exception):
            session.close()
    for pid in PIDS:
        with contextlib.suppress(psutil.Error):
            if alive(pid):
                psutil.Process(pid).kill()
    if PIDS:
        psutil.wait_procs(
            [psutil.Process(pid) for pid in PIDS if alive(pid)], timeout=2
        )
