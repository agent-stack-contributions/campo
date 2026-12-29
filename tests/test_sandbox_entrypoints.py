"""The host runs and probes sandbox modules by their flat names.

``release.RUN_HELPER`` runs ``python3 -m control_plane.sandbox.<name>`` in the
guest and checks for features with ``test -f <name>.py``. The guest's source
can be older or newer than the host's, so these names are a contract between
revisions. The systemd units that ``capacity``, ``dashboard_lease`` and
``access_check`` write run ``python3 -m`` targets too.

Each run below goes through ``release.entrypoint`` with this checkout as the
source, but the ``python3`` it finds is a stand-in. The stand-in runs the
module as Python would, and stops the process as soon as the module calls its
real main function, before that function does any work. So a renamed module,
a package that cannot run under ``-m``, or a re-export shim that never calls
main fails here.
"""

import ast
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from control_plane.sandbox import access_check, capacity, install, release

REPO_ROOT = Path(__file__).resolve().parents[1]
SANDBOX = REPO_ROOT / release.PACKAGE_DIR

# Each operation the host runs, the arguments and standard input it gets
# here, and the function in control_plane/sandbox that must be reached. The
# arguments only need to get the module as far as that call.
RUNS = {
    "guest": (["resume"], b"{}", "guest:main"),
    "install": (["--status"], b"", "install:cli"),
    "forge": (["check"], b"", "forge:main"),
    "lock": ([], b"", "forge:lock"),
    "doctor": ([], b"{}", "doctor:main"),
    "recovery": (["3100", "board"], b"", "recovery:main"),
    "owner_task": ([], b"{}", "owner_task:main"),
    "staff": ([], b"{}", "staff:main"),
    "cache": ([], b"", "cache:main"),
    "bundle": (["/nonexistent/bundle"], b"", "bundle:export"),
    "runner_enroll": ([], b"{}", "runner_enroll:main"),
    "testenv_network": ([], b"{}", "testenv_network:main"),
}

# Names the host checks for with ``check`` (``test -f``) or finds with
# ``revision_directory`` in a selected revision.
PROBES = {
    "compute",
    "doctor",
    "doctor_tools",
    "experiments",
    "guest",
    "install",
    "missions",
    "network_zones",
    "recovery",
    "testenv_network",
    "tool_delivery",
    "upgrade",
    "worker_limits",
    "worker_parking",
}

# Runs a module like ``python3 [-u] -m NAME ARGS`` or ``python3 [-u] -c CODE
# ARGS``, and exits with status 0 when the function named by
# CAMPO_PROBE_TARGET (``FILE:FUNCTION``) is called. Exits 3 if it never is.
STAND_IN = r"""
import json, os, runpy, sys

file, function = os.environ["CAMPO_PROBE_TARGET"].rsplit(":", 1)
arguments = sys.argv[1:]
if arguments[:1] == ["-u"]:
    arguments = arguments[1:]
sys.path[0] = os.getcwd()


def reached(frame, event, _arg):
    code = frame.f_code
    if (
        event == "call"
        and code.co_qualname == function
        and os.path.realpath(code.co_filename) == file
    ):
        print(json.dumps({"reached": function, "argv": sys.argv[1:]}), flush=True)
        os._exit(0)


flag, target, *rest = arguments
sys.setprofile(reached)
if flag == "-m":
    sys.argv = [target, *rest]
    runpy.run_module(target, run_name="__main__", alter_sys=True)
elif flag == "-c":
    sys.argv = ["-c", *rest]
    exec(compile(target, "<string>", "exec"), {"__name__": "__main__"})
else:
    raise SystemExit(f"unexpected interpreter arguments {arguments}")
sys.setprofile(None)
print(f"{target} finished without calling {function}", file=sys.stderr)
sys.exit(3)
"""


@pytest.fixture
def stand_in(tmp_path: Path) -> Path:
    """A directory whose ``python3`` is the stand-in, to put first on PATH."""
    script = tmp_path / "stand_in.py"
    script.write_text(STAND_IN, encoding="utf-8")
    directory = tmp_path / "bin"
    directory.mkdir()
    python3 = directory / "python3"
    python3.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} "
        f'{shlex.quote(str(script))} "$@"\n',
        encoding="utf-8",
    )
    python3.chmod(0o755)
    return directory


def target(name: str) -> str:
    module, function = name.split(":")
    return f"{(SANDBOX / f'{module}.py').resolve()}:{function}"


def run(
    argv: list[str], stand_in: Path, expected: str, data: bytes, cwd: Path
) -> subprocess.CompletedProcess[str]:
    environment = {
        **os.environ,
        "PATH": f"{stand_in}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": str(REPO_ROOT),
        "CAMPO_PROBE_TARGET": target(expected),
    }
    return subprocess.run(  # noqa: S603 -- fixed names from this file
        argv,
        input=data.decode(),
        cwd=cwd,
        env=environment,
        capture_output=True,
        text=True,
        # The stand-in stops each main right after its imports. The slowest
        # case takes about 0.6s locally, so 120s leaves room for a slow CI
        # runner. If it is exceeded, TimeoutExpired fails this one case, so
        # a hung import cannot stall the whole run. Set it too low and a slow
        # import looks like a hang. Before you change it, time the slowest
        # case on the slowest runner with pytest --durations=0.
        timeout=120,
        check=False,
    )


@pytest.mark.parametrize("operation", sorted(RUNS))
def test_each_operation_reaches_its_real_main(operation, stand_in, tmp_path):
    arguments, data, expected = RUNS[operation]
    argv = release.entrypoint(str(REPO_ROOT), operation, *arguments)
    done = run(argv, stand_in, expected, data, tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads(done.stdout) == {
        "reached": expected.split(":")[1],
        "argv": arguments,
    }


def check(name: str, cwd: Path) -> int:
    return subprocess.run(  # noqa: S603 -- fixed names from this file
        release.entrypoint(str(REPO_ROOT), "check", name),
        cwd=cwd,
        capture_output=True,
        # The check only runs `test -f` through sh -c. It takes under 5ms
        # locally, so 10s is plenty even on a slow runner. If it is exceeded,
        # subprocess raises TimeoutExpired instead of returning 1, so the
        # probe test fails with an error. It does not report the module as
        # missing. Before you change it, time the probes on the slowest
        # runner with pytest --durations=0.
        timeout=10,
        check=False,
    ).returncode


@pytest.mark.parametrize("name", sorted(PROBES))
def test_each_probed_name_is_found(name, tmp_path):
    assert check(name, tmp_path) == 0, f"check {name} failed; the host would refuse"


def test_check_refuses_a_missing_name(tmp_path):
    assert check("no_such_module", tmp_path) == 1


def _literal(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _calls(name: str) -> Iterator[tuple[Path, ast.Call]]:
    for path in sorted((REPO_ROOT / "control_plane").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        # Sandbox._supports passes its own argument on to ``check``. Its
        # callers name the module, and they are scanned under ``_supports``.
        wrapper = {
            id(node)
            for function in ast.walk(tree)
            if isinstance(function, ast.FunctionDef) and function.name == "_supports"
            for node in ast.walk(function)
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or id(node) in wrapper:
                continue
            called = node.func
            found = called.attr if isinstance(called, ast.Attribute) else None
            if isinstance(called, ast.Name):
                found = called.id
            if found == name:
                yield path, node


def _second_literal(path: Path, call: ast.Call, index: int = 1) -> str:
    value = _literal(call.args[index]) if len(call.args) > index else None
    assert value is not None, f"{path}:{call.lineno} needs a literal module name"
    return value


class _Everything(dict[str, Any]):
    """Settings that contain every name asked for.

    ``check_optional_features`` only probes the names it finds in the
    settings. With a fixed list here, a new name in its table would never be
    probed, so the test below could not notice it.
    """

    def __or__(self, _other: object) -> "_Everything":  # type: ignore[override]
        return self

    def __contains__(self, _name: object) -> bool:
        return True


def _features_checked() -> set[str]:
    """Ask check_optional_features for every feature it knows."""
    asked: set[str] = set()

    def supports(_source: str, feature: str) -> bool:
        asked.add(feature)
        return True

    release.check_optional_features(
        supports,
        "source",
        _Everything(worker_parking={"enabled": True}),
        {"project_tools": True},
        {"tool": {}},
    )
    return asked


def test_the_lists_above_cover_every_name_the_host_uses():
    runs: set[str] = set()
    probes = _features_checked()
    for path, call in _calls("entrypoint"):
        operation = _second_literal(path, call)
        if operation == "check":
            probes.add(_second_literal(path, call, 2))
        else:
            runs.add(operation)
    for name in ("_supports", "revision_directory"):
        probes.update(_second_literal(path, call) for path, call in _calls(name))
    assert runs == set(RUNS)
    assert probes == PROBES


def _unit_commands() -> list[list[str]]:
    """The ExecStart command of every unit capacity and access_check write."""
    written = Mock()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(install, "run", written)
        capacity.enable(Path("/campo"), Path("/private"), Path("/state"))
    texts = [
        entry.kwargs["data"]
        for entry in written.call_args_list
        if "data" in entry.kwargs
    ]
    texts += access_check.units(Path("/private"), 3000).values()
    return [
        shlex.split(line.removeprefix("ExecStart="))
        for text in texts
        for line in text.splitlines()
        if line.startswith("ExecStart=")
    ]


# The function each unit's ``python3 -m`` command must reach.
UNIT_TARGETS = {
    ("control_plane.sandbox.capacity", "/private", "/state"): "capacity:respond",
    (
        "control_plane.sandbox.capacity",
        "/private",
        "/state",
        "sweep",
    ): "dashboard_lease:sweep",
    ("control_plane.sandbox.access_check", "/private", "3000"): "access_check:main",
}


def test_every_unit_command_is_listed():
    commands = _unit_commands()
    assert {tuple(argv[:2]) for argv in commands} == {("/usr/bin/python3", "-m")}
    assert {tuple(argv[2:]) for argv in commands} == set(UNIT_TARGETS)


@pytest.mark.parametrize("command", sorted(UNIT_TARGETS), ids=" ".join)
def test_each_unit_command_reaches_its_real_main(command, stand_in):
    expected = UNIT_TARGETS[command]
    # The units run python3 straight from the source directory, not through
    # the helper.
    done = run(
        [str(stand_in / "python3"), "-m", *command], stand_in, expected, b"", REPO_ROOT
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads(done.stdout)["reached"] == expected.split(":")[1]
