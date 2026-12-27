#!/usr/bin/python3
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

if len(sys.argv) > 1 and sys.argv[1] == "--child":
    markers = Path(sys.argv[2])
    active = markers / sys.argv[3]
    while True:
        with active.open("a") as stream:
            stream.write(str(time.time()) + "\n")
        time.sleep(0.05)

home = Path(os.environ["CODEX_HOME"])
markers = home / "markers"
markers.mkdir(parents=True, exist_ok=True)
scenario_path = home / "scenario"
scenario = scenario_path.read_text().strip() if scenario_path.exists() else "default"
(markers / "root.pid").write_text(str(os.getpid()))
thread_count = 0
turn_count = 0
current_thread = None
followup_second_root = (
    scenario == "followup" and (markers / "first-root-interrupted").exists()
)


def record(name, payload):
    with (markers / name).open("a") as stream:
        stream.write(json.dumps(payload) + "\n")


def send(payload):
    record("sent.jsonl", payload)
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def spawn_child(pid_name, active_name):
    child = subprocess.Popen(  # noqa: S603 -- fixed fake app-server child
        [sys.executable, __file__, "--child", str(markers), active_name],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    (markers / pid_name).write_text(str(child.pid))
    return child.pid


def release_late_child():
    while not (markers / "release-late").exists():
        time.sleep(0.01)
    spawn_child("late-child.pid", "late-child.active")


if scenario == "late":
    threading.Thread(target=release_late_child, daemon=True).start()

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
        thread_count += 1
        current_thread = f"thread-{os.getpid()}-{thread_count}"
        record(
            "thread-starts.jsonl",
            {
                "pid": os.getpid(),
                "thread": current_thread,
                "params": msg.get("params") or {},
            },
        )
        result = {"thread": {"id": current_thread}}
    elif method == "turn/start":
        turn_count += 1
        turn_id = f"turn-{os.getpid()}-{turn_count}"
        record(
            "turn-starts.jsonl",
            {"pid": os.getpid(), "thread": current_thread, "turn": turn_id},
        )
        if scenario == "deadline" and turn_count == 1:
            spawn_child("deadline-child.pid", "deadline-child.active")
        elif scenario == "followup" and turn_count == 1:
            spawn_child("followup-child.pid", "followup-child.active")
        result = {"turn": {"id": turn_id}}
        response = {"id": msg["id"], "result": result}
        send(response)
        if scenario == "followup" and (turn_count > 1 or followup_second_root):
            note = {
                "jsonrpc": "2.0",
                "method": "turn/completed",
                "params": {
                    "threadId": current_thread,
                    "turnId": turn_id,
                    "turn": {"id": turn_id, "status": "completed"},
                },
            }
            send(note)
        continue
    elif method == "turn/interrupt":
        result = {}
        response = {"id": msg["id"], "result": result}
        send(response)
        if scenario in {"late", "deadline"} or (
            scenario == "followup" and turn_count == 1
        ):
            if scenario == "followup":
                (markers / "first-root-interrupted").write_text("done")
            sys.exit(0)
        continue
    send({"id": msg["id"], "result": result})
