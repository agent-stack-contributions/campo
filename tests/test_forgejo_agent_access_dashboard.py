"""Dashboard and lease timeout tests for the trusted Forgejo reconciler."""

import json
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_forgejo_agent_access import COMPANY, DEVELOPER, MODULE, PROJECT


def test_stale_capacity_socket_allows_direct_access(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    path = Path("capacity.sock")
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
    monkeypatch.setitem(MODULE, "Path", lambda _: path)
    grant = SimpleNamespace(dashboard="http://localhost:18643")
    with MODULE["dashboard_lease"](grant):
        assert "trying direct access" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 300.0),
        ("", 300.0),
        ("invalid", 300.0),
        ("0", 300.0),
        ("-5000", 300.0),
        ("10000", 30.0),
        ("450000", 450.0),
        ("9999999", 1800.0),
    ],
)
def test_refresh_lease_timeout_parses_and_clamps(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("PAPERCLIP_HERMES_CAPACITY_TIMEOUT_MS", raising=False)
    else:
        monkeypatch.setenv("PAPERCLIP_HERMES_CAPACITY_TIMEOUT_MS", raw)
    assert MODULE["refresh_lease_timeout"]() == expected


def test_dashboard_lease_default_and_refresh_timeouts(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = Path("capacity.sock")
    path.touch()
    seen: list[float] = []

    class FakeSocket:
        def __init__(self, *_args):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def settimeout(self, value):
            seen.append(value)

        def connect(self, _addr):
            raise ConnectionRefusedError

    monkeypatch.setitem(MODULE, "Path", lambda _: path)
    monkeypatch.setattr(socket, "socket", FakeSocket)
    grant = SimpleNamespace(dashboard="http://localhost:18643")
    with MODULE["dashboard_lease"](grant):
        pass
    monkeypatch.setenv("PAPERCLIP_HERMES_CAPACITY_TIMEOUT_MS", "450000")
    with MODULE["dashboard_lease"](grant, timeout=MODULE["refresh_lease_timeout"]()):
        pass
    assert seen == [25, 450.0]


def test_refresh_passes_capacity_timeout_to_dashboard_lease(tmp_path, monkeypatch):
    from contextlib import contextmanager

    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    hermes_policy = tmp_path / "hermes-policy.json"
    hermes_policy.write_text(json.dumps({"companyId": COMPANY, "projectId": PROJECT}))
    saved_path = state_dir / f"{COMPANY}.{DEVELOPER}"
    saved_path.write_text(
        json.dumps(
            {"phase": "preparing", "grant": {"dashboard": "http://127.0.0.1:18643"}}
        )
    )
    calls: list[float | None] = []

    @contextmanager
    def fake_lease(_grant, *, timeout=None):
        calls.append(timeout)
        yield

    grant = SimpleNamespace(
        reconciler=lambda: SimpleNamespace(enroll=lambda: None),
        dashboard="http://127.0.0.1:18643",
    )
    monkeypatch.setenv("PAPERCLIP_HERMES_CAPACITY_TIMEOUT_MS", "420000")
    monkeypatch.setitem(MODULE, "dashboard_lease", fake_lease)
    monkeypatch.setitem(MODULE, "is_v2", lambda _p: True)
    monkeypatch.setitem(MODULE, "asdict", lambda _g: {"dashboard": grant.dashboard})
    monkeypatch.setitem(MODULE, "replace", lambda g, **_kw: g)
    monkeypatch.setitem(
        MODULE, "Enrollment", SimpleNamespace(for_agent=lambda *_a: None)
    )
    monkeypatch.setitem(MODULE, "Grant", SimpleNamespace(restore=lambda _d: grant))
    monkeypatch.setitem(MODULE, "save", lambda *_a: None)
    MODULE["refresh"](
        {
            "companies": {COMPANY: {}},
            "agents": {COMPANY: {DEVELOPER: {}}},
            "hermesPolicyFile": str(hermes_policy),
            "stateDirectory": str(state_dir),
        }
    )
    assert calls == [420.0]
