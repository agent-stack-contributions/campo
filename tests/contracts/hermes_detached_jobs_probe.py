"""Finish a Codex turn, close its idle session, and report which jobs still run."""

import asyncio
import contextlib
import importlib
import json
import sys
import threading
import time
from pathlib import Path

# The contract runs in Hermes' image, which includes psutil but no stub package.
import psutil  # type: ignore[import-untyped]

if len(sys.argv) != 4:
    raise SystemExit("usage: probe.py HERMES_SOURCE WORK_DIR shutdown|idle")
sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
work = Path(sys.argv[2]).resolve()
work.mkdir(parents=True)
trigger = sys.argv[3]

# Hermes puts its unpatched source first on sys.path during start-up, so load the
# patched packages before that can happen.
for package in ("agent", "gateway"):
    importlib.import_module(package)
app_server = importlib.import_module("agent.transports.codex_app_server")
assert hasattr(app_server, "_reap_marked"), app_server.__file__

AIAgent = importlib.import_module("run_agent").AIAgent
GatewayRunner = importlib.import_module("gateway.run").GatewayRunner
CodexAppServerSession = importlib.import_module(
    "agent.transports.codex_app_server_session"
).CodexAppServerSession

FAKE = Path(__file__).with_name("hermes_detached_jobs_codex.py")
NAMES = ("child", "unmarked_child", "detached", "unmarked_detached")


# 15 seconds is for one step on a busy worker: a job writing its PID file, or Codex
# exiting. Hermes gives Codex 3 seconds to exit, then kills it and waits 1 more, so a
# limit under about 5 fails a correct close. A longer one only delays a real failure.
# After a change, retest a slow job start, and "idle" with a Codex that ignores SIGTERM:
# shutdown waits for the close, but the idle sweep closes in a background thread.
def wait_until(check, what, timeout=15):
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, f"timed out: {what}"
        time.sleep(0.05)


def alive(process):
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def job(name):
    path = work / "codex/jobs" / name
    wait_until(lambda: path.exists() and path.read_text(), f"{name} did not start")
    return psutil.Process(int(path.read_text()))


# Skip the constructors, which need a full configuration. The cache, shutdown and
# close methods below are the real ones.
session = CodexAppServerSession(
    cwd=str(work), codex_bin=str(FAKE), codex_home=str(work / "codex")
)
agent = object.__new__(AIAgent)
agent._codex_session = session
agent._last_activity_ts = 0.0
runner = object.__new__(GatewayRunner)
runner._agent_cache = {"idle-chat": (agent, "signature")}
runner._agent_cache_lock = threading.Lock()
runner._restart_requested = False
runner._restart_detached = False
runner._running_agents = {}
runner.adapters = {}
runner._profile_adapters = {}

jobs = {}
try:
    # The fake completes its turn at once, so 20 seconds only stops a lost
    # "turn/completed" from using Hermes' 600-second default. It starts after Hermes'
    # own start-up limits. Too short, and a busy worker reports a turn error. After a
    # change, retest a slow turn and one that never completes.
    turn = session.run_turn("go", turn_timeout=20)
    assert turn.error is None, turn.error
    assert not turn.interrupted
    codex = session._client._proc
    jobs = {name: job(name) for name in NAMES}
    tree = {process.pid for process in psutil.Process(codex.pid).children(True)}
    after_turn = {name: alive(process) for name, process in jobs.items()}
    in_tree = {name: process.pid in tree for name, process in jobs.items()}

    if trigger == "shutdown":
        context = GatewayRunner._StopContext(
            deferred_count=lambda: 0, started_at=time.monotonic()
        )
        asyncio.run(runner._stop_finalize_agents_and_adapters(context))
    else:
        assert runner._sweep_idle_cached_agents() == 1
    wait_until(lambda: codex.poll() is not None, "Codex kept running")
    # Closing sweeps after Codex exits, so give every job time to be stopped.
    marked = [jobs[name] for name in NAMES if name != "unmarked_detached"]
    # Hermes sweeps the process tree, then the marked jobs, and waits up to 1 second in
    # each before SIGKILL. 8 seconds leaves room for a busy worker. Too short, and a job
    # about to be stopped is reported as a survivor. After a change, retest "idle" with
    # jobs that ignore SIGTERM.
    with contextlib.suppress(AssertionError):
        wait_until(lambda: not any(map(alive, marked)), "", timeout=8)
    time.sleep(1.5)  # Longer than the sweep's one-second wait before SIGKILL.
    after_close = {name: alive(process) for name, process in jobs.items()}
    print(
        json.dumps(
            {"after_turn": after_turn, "in_tree": in_tree, "after_close": after_close}
        )
    )
finally:
    session.close()
    # Read the PID files: a turn that failed part-way may have started some jobs.
    for path in (work / "codex/jobs").glob("*"):
        with contextlib.suppress(psutil.Error, ValueError):
            process = psutil.Process(int(path.read_text()))
            if str(path) in process.cmdline():
                process.kill()
