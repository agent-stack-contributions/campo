#!/usr/bin/python3
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

if len(sys.argv) > 1 and sys.argv[1] == "--detached-child":
    markers = Path(sys.argv[2])
    (markers / "detached.pid").write_text(str(os.getpid()))
    active = markers / "detached.active"
    while True:
        with active.open("a") as stream:
            stream.write(str(time.time()) + "\n")
        time.sleep(0.05)

if len(sys.argv) > 1 and sys.argv[1] == "--child":
    markers = Path(sys.argv[2])
    active = markers / "child.active"
    while True:
        with active.open("a") as stream:
            stream.write(str(time.time()) + "\n")
        time.sleep(0.05)

home = Path(os.environ["CODEX_HOME"])
markers = home / "markers"
markers.mkdir(parents=True, exist_ok=True)
label = home.name


def spawn_detached():
    # The shell exits immediately; setsid and the background child are reparented.
    command = f"setsid {shlex.quote(sys.executable)} {shlex.quote(__file__)} --detached-child {shlex.quote(str(markers))} >/dev/null 2>&1 &"
    subprocess.Popen(  # noqa: S603 -- fixed fake app-server detached child
        ["/bin/sh", "-c", command],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


(markers / "root.pid").write_text(str(os.getpid()))
for line in sys.stdin:
    try:
        msg = json.loads(line)
    except json.JSONDecodeError:
        continue
    if "id" not in msg:
        continue
    method = msg.get("method")
    result = {}
    if method == "thread/start":
        result = {"thread": {"id": "thread-" + str(os.getpid())}}
    elif method == "turn/start":
        child = subprocess.Popen(  # noqa: S603 -- fixed fake app-server child
            [sys.executable, __file__, "--child", str(markers)],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        (markers / "child.pid").write_text(str(child.pid))
        spawn_detached()
        result = {"turn": {"id": "turn-" + str(os.getpid())}}
    elif method == "turn/interrupt":
        result = {}
        response = {"id": msg["id"], "result": result}
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()
        if label == "run-a":
            sys.exit(0)
        continue
    sys.stdout.write(json.dumps({"id": msg["id"], "result": result}) + "\n")
    sys.stdout.flush()
