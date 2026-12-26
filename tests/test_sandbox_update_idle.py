"""The read-only idle action never stops or restores sandbox services."""

from pathlib import Path
from typing import ClassVar
from unittest.mock import Mock

import pytest

from control_plane.sandbox import drain_guest


class PaperclipStub:
    runs: ClassVar[list[dict[str, str]]] = []

    def __init__(self, port: int, deadline: float) -> None:
        del port, deadline

    def call(self, path: str, body: dict[str, str] | None = None) -> object:
        del body
        if path == "/api/auth/sign-in/email":
            return {}
        if path == "/api/companies":
            return [{"id": "company"}]
        if path == "/api/companies/company/live-runs":
            return self.runs
        raise AssertionError(path)


@pytest.fixture
def idle_guest(tmp_path, monkeypatch):
    password = tmp_path / "paperclip-password"
    password.write_text("fixture-password\n")
    monkeypatch.setattr(drain_guest, "DOCKER_BIN", Path(__file__))
    monkeypatch.setattr(drain_guest, "Paperclip", PaperclipStub)
    monkeypatch.setattr(drain_guest, "containers", lambda service: ["server"])
    monkeypatch.setattr(drain_guest, "paperclip_port", lambda server: 12345)
    resume = Mock()
    stop = Mock()
    monkeypatch.setattr(drain_guest, "resume", resume)
    monkeypatch.setattr(drain_guest, "stop_services", stop)
    return password, resume, stop


def test_idle_refuses_a_live_run_without_touching_services(idle_guest):
    password, resume, stop = idle_guest
    PaperclipStub.runs = [{"id": "run-1"}]

    with pytest.raises(SystemExit, match="did not drain"):
        drain_guest.main("idle", password, 0)

    resume.assert_not_called()
    stop.assert_not_called()


def test_idle_passes_without_stopping_or_restoring_services(idle_guest):
    password, resume, stop = idle_guest
    PaperclipStub.runs = []

    drain_guest.main("idle", password, 0)

    resume.assert_not_called()
    stop.assert_not_called()
