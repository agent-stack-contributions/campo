"""Gateway migration checks use the target worker, not a shared inventory."""

import importlib.util
import json
import socket
import subprocess
from pathlib import Path

import pytest

script = Path(__file__).parents[1] / "components/agent-runtime/hermes/check_worker.py"
spec = importlib.util.spec_from_file_location("check_worker", script)
assert spec
assert spec.loader
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


@pytest.fixture
def policy(tmp_path, monkeypatch):
    path = tmp_path / "roles.json"
    path.write_text(
        json.dumps(
            {
                "writer": {
                    "required": ["mcp__docs__write"],
                    "optional": ["mcp__docs__read"],
                },
                "reader": {"required": ["mcp__docs__read"]},
            }
        )
    )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("API_SERVER_PORT", "8642")
    monkeypatch.setattr(worker, "listening", lambda: True)
    return path


def test_fresh_discovery_per_worker(policy, monkeypatch, capsys):
    answers = iter([b'["mcp__docs__write"]', b"[]", b'["mcp__docs__write"]'])

    def run(command, **kwargs):
        assert kwargs["capture_output"]
        assert kwargs["timeout"] > 300
        return subprocess.CompletedProcess(
            command, 0, next(answers), b"listen EINVAL PRIVATE"
        )

    monkeypatch.setattr(subprocess, "run", run)
    assert worker.check(policy, "writer") == 0
    assert "Optional MCP tools missing: mcp__docs__read" in capsys.readouterr().out
    monkeypatch.setenv("HERMES_HOME", str(policy.parent / "longer-profile"))
    assert worker.check(policy, "writer") == 1
    output = capsys.readouterr().out
    assert "Gateway listener: up" in output
    assert "missing mcp__docs__write" in output
    assert "MCP launcher could not create a socket" in output
    assert "PRIVATE" not in output
    assert worker.check(policy, "reader") == 1


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (("EINVAL", "listen"), True),
        (("EINVAL", "open"), False),
        (("EACCES", "listen"), False),
    ],
)
def test_node_stderr_tail(policy, monkeypatch, capsys, error, expected):
    code, syscall = error
    tail = f"""    code: '{code}',
    errno: -22,
    syscall: '{syscall}',
    address: '/private/tsx-1000/42.pipe',
    port: -1
  }}

  Node.js v26.12.1"""

    timestamped = "\n".join(
        f"    2026-12-28 08:23:06,904 {line}" for line in tail.splitlines()
    )

    def run(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, b"[]", timestamped.encode())

    monkeypatch.setattr(subprocess, "run", run)
    assert worker.check(policy, "reader") == 1
    output = capsys.readouterr()
    assert ("MCP launcher could not create a socket" in output.out) is expected
    assert "/private/" not in output.out + output.err


def test_listener_down_blocks_ready_tools(policy, monkeypatch, capsys):
    monkeypatch.setattr(worker, "listening", lambda: False)
    monkeypatch.setattr(worker, "discover", lambda: ({"mcp__docs__read"}, False))
    assert worker.check(policy, "reader") == 1
    output = capsys.readouterr().out
    assert "Gateway listener: down" in output
    assert "Required MCP tools: ready" in output


@pytest.mark.parametrize(
    "error",
    [
        subprocess.TimeoutExpired("PRIVATE", 1),
        subprocess.CalledProcessError(1, "PRIVATE"),
        ValueError("PRIVATE"),
    ],
)
def test_discovery_errors_are_private(policy, monkeypatch, capsys, error):
    def fail():
        raise error

    monkeypatch.setattr(worker, "discover", fail)
    assert worker.check(policy, "writer") == 2
    output = capsys.readouterr()
    assert "discovery failed" in output.out
    assert "PRIVATE" not in output.out + output.err


@pytest.mark.parametrize(
    "entry",
    [
        {},
        {"required": []},
        {"required": "bad"},
        {"required": ["bad name"]},
        {"required": [], "optonal": []},
    ],
)
def test_bad_policy_fails_closed(policy, entry, monkeypatch):
    monkeypatch.setattr(worker, "discover", lambda: (set(), False))
    policy.write_text(json.dumps({"writer": entry}))
    assert worker.check(policy, "writer") == 2
    assert worker.check(policy, "unknown") == 2


@pytest.mark.parametrize("host", ["127.0.0.2", "0.0.0.0"])  # noqa: S104 -- map wildcard to loopback, never bind it
def test_worker_listener(monkeypatch, host):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1" if host == "0.0.0.0" else host, 0))  # noqa: S104 -- map wildcard to loopback, never bind it
        listener.listen()
        monkeypatch.setenv("API_SERVER_HOST", host)
        monkeypatch.setenv("API_SERVER_PORT", str(listener.getsockname()[1]))
        assert worker.listening()
    assert not worker.listening()


def test_discovery_child(tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "__init__.py").touch()
    (tools / "mcp_tool_config.py").write_text(
        'def _load_mcp_config(): return {"docs": {"lazy": True}}'
    )
    (tools / "mcp_tool_discovery.py").write_text(
        "def register_mcp_servers(servers):\n"
        '    return [] if servers["docs"]["lazy"] else ["mcp__docs__read"]'
    )
    # Isolated Python ignores PYTHONPATH. Add the test package in the child.
    monkeypatch.setattr(
        worker,
        "DISCOVER",
        f"import sys; sys.path.insert(0, {str(tmp_path)!r})\n" + worker.DISCOVER,
    )
    assert worker.discover() == ({"mcp__docs__read"}, False)


def test_discovery_child_redirects_noisy_stdout_to_stderr(tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "__init__.py").touch()
    (tools / "mcp_tool_config.py").write_text(
        "import os\n"
        'print("noisy python stdout")\n'
        'os.write(1, b"noisy fd1 stdout\\n")\n'
        'def _load_mcp_config(): return {"docs": {"lazy": True}}\n'
    )
    (tools / "mcp_tool_discovery.py").write_text(
        "def register_mcp_servers(servers):\n"
        '    print("noisy discovery log")\n'
        '    return ["mcp__docs__read"]\n'
    )
    monkeypatch.setattr(
        worker,
        "DISCOVER",
        f"import sys; sys.path.insert(0, {str(tmp_path)!r})\n" + worker.DISCOVER,
    )
    assert worker.discover() == ({"mcp__docs__read"}, False)


@pytest.mark.parametrize("bad_port", [None, "", "abc", "0", "65536"])
def test_invalid_or_missing_api_server_port_exits_2(
    policy, monkeypatch, capsys, bad_port
):
    if bad_port is None:
        monkeypatch.delenv("API_SERVER_PORT", raising=False)
    else:
        monkeypatch.setenv("API_SERVER_PORT", bad_port)
    monkeypatch.setattr(
        worker,
        "discover",
        lambda: pytest.fail("discover must not run with invalid API_SERVER_PORT"),
    )
    assert worker.check(policy, "reader") == 2
    assert "API_SERVER_PORT" in capsys.readouterr().out
