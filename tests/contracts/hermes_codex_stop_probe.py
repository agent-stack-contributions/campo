import contextlib
import importlib
import json
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any

# The contract runs in Hermes' image, which includes psutil but no stub package.
import psutil  # type: ignore[import-untyped]

if len(sys.argv) != 3:
    raise SystemExit("usage: probe.py HERMES_SOURCE WORK_DIR")
source = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(source))
runtime = importlib.import_module("agent.codex_runtime")
CodexAppServerSession = importlib.import_module(
    "agent.transports.codex_app_server_session"
).CodexAppServerSession

ROOT = Path(sys.argv[2]).resolve()
ROOT.mkdir(parents=True, exist_ok=True)
FAKE = Path(__file__).with_name("hermes_codex_stop_codex.py")
WORK = ROOT / "contract-work"
WORK.mkdir(exist_ok=True)

# Keep the real session and turn loop; only model/transcript post-processing is stubbed.
runtime.__dict__["_ensure_codex_session"] = lambda agent, messages: None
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


class Agent:
    def __init__(self, label):
        self._codex_session = CodexAppServerSession(
            cwd=str(WORK),
            codex_bin=str(FAKE),
            codex_home=str(ROOT / label),
        )
        self._interrupt_requested = False
        self._interrupt_message = None
        self.session_db = None
        self.session_id = label
        self.model = "dummy-model"

    def clear_interrupt(self):
        self._interrupt_requested = False


for label in ("run-a", "run-b"):
    shutil.rmtree(ROOT / label, ignore_errors=True)
agents = [Agent("run-a"), Agent("run-b")]
threads: list[threading.Thread] = []
errors: list[str] = []
handles: dict[str, dict[str, Any]] = {}


def run(agent):
    try:
        runtime.run_codex_app_server_turn(
            agent,
            user_message="go",
            original_user_message="go",
            messages=[],
            effective_task_id="dummy",
        )
    except Exception as exc:
        errors.append(repr(exc))


for agent in agents:
    thread = threading.Thread(target=run, args=(agent,), daemon=True)
    thread.start()
    threads.append(thread)


def wait_for(path, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists() and path.read_text().strip():
            return int(path.read_text().strip())
        time.sleep(0.05)
    raise AssertionError("missing " + str(path))


def alive(handle):
    try:
        return handle.is_running() and handle.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def wait_gone(handle, timeout=8):
    deadline = time.time() + timeout
    while time.time() < deadline and alive(handle):
        time.sleep(0.05)
    assert not alive(handle), f"process {handle.pid} survived"


try:
    pids: dict[str, dict[str, int]] = {}
    handles = {}
    for label in ("run-a", "run-b"):
        markers = ROOT / label / "markers"
        pids[label] = {
            "root": wait_for(markers / "root.pid"),
            "child": wait_for(markers / "child.pid"),
            "detached": wait_for(markers / "detached.pid"),
        }
        for kind in ("child", "detached"):
            deadline = time.time() + 10
            while time.time() < deadline and not (markers / f"{kind}.active").exists():
                time.sleep(0.05)
            assert (markers / f"{kind}.active").exists(), f"{kind} did not start"
        handles[label] = {key: psutil.Process(pid) for key, pid in pids[label].items()}

    agents[0]._interrupt_requested = True
    agents[0]._codex_session.request_interrupt()
    threads[0].join(15)
    assert not threads[0].is_alive(), "stopped turn did not return"
    for kind in ("child", "detached"):
        wait_gone(handles["run-a"][kind])
        assert not alive(handles["run-a"][kind]), f"stopped run {kind} child survived"
    active_a = ROOT / "run-a" / "markers" / "child.active"
    count_a = len(active_a.read_text().splitlines())
    time.sleep(0.4)
    assert len(active_a.read_text().splitlines()) == count_a, (
        "stopped run child kept writing"
    )
    assert alive(handles["run-b"]["child"]), "other run child was killed"
    assert alive(handles["run-b"]["detached"]), "other run detached child was killed"
    active_b = ROOT / "run-b" / "markers" / "child.active"
    count_b = len(active_b.read_text().splitlines())
    time.sleep(0.4)
    assert len(active_b.read_text().splitlines()) > count_b, (
        "other run child stopped writing"
    )
    assert not errors, errors
    print(
        json.dumps(
            {
                "stopped_child_gone": True,
                "stopped_detached_child_gone": True,
                "other_child_alive": True,
                "other_detached_child_alive": True,
                "errors": errors,
            }
        )
    )
finally:
    for agent in agents:
        session = agent._codex_session
        if session is not None:
            with contextlib.suppress(Exception):
                session.close()
    for thread in threads:
        thread.join(2)
    for group in handles.values():
        for handle in group.values():
            with contextlib.suppress(psutil.Error):
                if handle.is_running():
                    handle.kill()
    all_handles = [handle for group in handles.values() for handle in group.values()]
    psutil.wait_procs(all_handles, timeout=2)
