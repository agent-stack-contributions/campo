"""Stock Runner qualification only; no runner or watcher is installed on a live host."""

import hashlib
import json
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path

import yaml

from .native import ROOT, command


def capture_actions(forge):
    # Inspect only this disposable server's own native log storage. Forgejo15's
    # public API does not expose the GitHub job-log endpoints.
    directories = command(
        [
            "docker",
            "exec",
            "--user",
            "1000",
            forge.name,
            "find",
            "/var/lib/gitea",
            "-type",
            "d",
            "-name",
            "actions_log",
        ]
    ).splitlines()
    if not directories:
        forge.events.append(
            {
                "case": "native-job-log-not-created",
                "reason": "No native job has produced a log yet",
            }
        )
        return ""
    assert len(directories) == 1
    root = directories[0]
    paths = command(
        ["docker", "exec", "--user", "1000", forge.name, "find", root, "-type", "f"]
    ).splitlines()
    if not paths:
        forge.events.append(
            {
                "case": "native-job-log-not-created",
                "reason": "No task reached execution",
            }
        )
        return ""
    logs = []
    for path in paths:
        assert path.startswith(root + "/")
        if not path.endswith(".log"):
            continue
        log = command(
            [
                "docker",
                "exec",
                "--user",
                "1000",
                forge.name,
                "head",
                "-c",
                "4194304",
                path,
            ]
        )
        logs.append(log)
        forge.events.append({"case": "native-job-log", "path": path, "output": log})
    assert logs, "Native server log directory contains no text fixture job logs"
    return "\n".join(logs)


@contextmanager
def native_runners(forge):
    binary = Path(os.environ["FORGEJO_RUNNER_BINARY"]).resolve()
    lock = yaml.safe_load((ROOT / "config/catalog/forgejo-runner.yml").read_text())[
        "forgejo_runner"
    ]
    assert hashlib.sha256(binary.read_bytes()).hexdigest() == lock["sha256"]
    image = "native-runner-qualification:" + forge.name
    command(
        ["docker", "build", "-q", "--network=none", "-t", image, "-"],
        input=(ROOT / "qualification/ci/forgejo-runner.Dockerfile").read_text(),
    )
    inspected = json.loads(command(["docker", "inspect", forge.name]))[0]
    address = inspected["NetworkSettings"]["Networks"][forge.name]["IPAddress"]
    runner_origin = "http://" + address + ":3000"
    forge.events.append(
        {
            "case": "fixture-runner-connection",
            "runner_origin": runner_origin,
            "operator_origin": forge.origin,
        }
    )
    processes = []
    registrations = []
    try:
        for lane in ("lan", "offline"):
            status, registered = forge.api(
                "owner",
                "POST",
                "/repos/sample-studio/example-project/actions/runners",
                {"name": "qualification-" + lane},
            )
            assert status == 201
            registrations.append(registered["id"])
            directory = forge.root / ("runner-" + lane)
            directory.mkdir(mode=0o700)
            token = directory / "token"
            token.write_text(registered["token"])
            token.chmod(0o600)
            configuration = {
                "log": {"level": "info", "job_level": "info"},
                "runner": {
                    "capacity": 1,
                    "timeout": "5m",
                    "shutdown_timeout": "15s",
                    "envs": {},
                    "env_file": "",
                    "fetch_interval": "1s",
                    "report_interval": "1s",
                    "labels": [],
                },
                "cache": {"enabled": False},
                "container": {
                    "network": forge.name if lane == "lan" else "none",
                    "privileged": False,
                    "options": "--read-only --tmpfs=/tmp:rw,nosuid,nodev,size=256m --cap-drop=ALL --cap-add=SETUID --cap-add=SETGID --security-opt=no-new-privileges --pids-limit=64 --memory=512m --cpus=1",
                    "valid_volumes": [],
                    "docker_host": "-",
                    "force_pull": False,
                },
                "server": {
                    "connections": {
                        "qualification": {
                            "url": runner_origin,
                            "uuid": registered["uuid"],
                            "token_url": "file:" + str(token),
                            "labels": ["native-" + lane + ":docker://" + image],
                        }
                    }
                },
            }
            config = directory / "runner.yml"
            config.write_text(yaml.safe_dump(configuration))
            log = (directory / "log.txt").open("w")
            process = subprocess.Popen(  # noqa: S603 -- hash-verified published Runner, synthetic scoped registration
                [str(binary), "-c", str(config), "daemon"],
                cwd=directory,
                env={"PATH": os.environ["PATH"], "HOME": str(directory)},
                stdout=log,
                stderr=log,
            )
            processes.append((process, log, lane))
        yield
    finally:
        try:
            capture_actions(forge)
        finally:
            for process, log, lane in processes:
                process.terminate()
                process.wait(timeout=25)
                log.close()
                forge.events.append(
                    {
                        "case": "native-runner-log",
                        "lane": lane,
                        "output": (
                            forge.root / ("runner-" + lane) / "log.txt"
                        ).read_text(),
                    }
                )
            for identifier in registrations:
                assert forge.api(
                    "owner",
                    "DELETE",
                    f"/repos/sample-studio/example-project/actions/runners/{identifier}",
                )[0] in {200, 204}
            command(["docker", "image", "rm", image])
