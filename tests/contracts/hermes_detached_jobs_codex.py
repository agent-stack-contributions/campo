#!/usr/bin/python3
"""Fake Codex app server whose turn starts four long-running jobs."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

MARKER = "HERMES_CODEX_SESSION_MARKER"

if len(sys.argv) > 1 and sys.argv[1] == "--job":
    Path(sys.argv[2]).write_text(str(os.getpid()))
    # Killing the probe skips its cleanup, and a slow job can start after that cleanup
    # has looked for it. So each job also ends by itself. The caller sets a time longer
    # than its own limit, or a job could end early and look as if Hermes stopped it.
    time.sleep(float(os.environ["JOB_SECONDS"]))
    sys.exit()

jobs = Path(os.environ["CODEX_HOME"]) / "jobs"
jobs.mkdir(parents=True, exist_ok=True)


def start(name, *, detached, marked):
    """Start a job; a detached one loses its parent as soon as the shell exits."""
    env = dict(os.environ)
    if not marked:
        del env[MARKER]
    command = [sys.executable, __file__, "--job", str(jobs / name)]
    if detached:
        command = ["/bin/sh", "-c", 'setsid "$@" &', "sh", *command]
    process = subprocess.Popen(  # noqa: S603 -- fixed fake app-server job
        command,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if detached:
        process.wait()


for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    result = {}
    if msg["method"] == "thread/start":
        result = {"thread": {"id": "thread"}}
    elif msg["method"] == "turn/start":
        start("child", detached=False, marked=True)
        start("unmarked_child", detached=False, marked=False)
        start("detached", detached=True, marked=True)
        start("unmarked_detached", detached=True, marked=False)
        result = {"turn": {"id": "turn"}}
    sys.stdout.write(json.dumps({"id": msg["id"], "result": result}) + "\n")
    sys.stdout.flush()
    if msg["method"] == "turn/start":
        done = {
            "method": "turn/completed",
            "params": {
                "threadId": "thread",
                "turn": {"id": "turn", "status": "completed", "items": []},
            },
        }
        sys.stdout.write(json.dumps(done) + "\n")
        sys.stdout.flush()
