"""A cancel that times out is not reported as a failed cancel."""

from types import SimpleNamespace

import pytest

from control_plane.sandbox import drain_guest


@pytest.fixture
def password_file(tmp_path):
    password = tmp_path / "paperclip-password"
    password.write_text("fake-password\n")
    return password


@pytest.fixture
def fake_clock(monkeypatch):
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(
        drain_guest, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)
    )
    return now


def test_cancel_timeout_is_not_reported_as_a_failed_cancel(
    password_file, fake_clock, monkeypatch, capsys
):
    class TimeoutPaperclip:
        sweep = 0

        def __init__(self, port, deadline):
            del port, deadline

        def call(self, path, body=None, *, method=None):
            if path == "/api/auth/sign-in/email":
                return {}
            if path == "/api/companies":
                return [{"id": "company"}]
            if path.endswith("/live-runs"):
                type(self).sweep += 1
                return [{"id": "run-1"}] if type(self).sweep == 1 else []
            if path.endswith("/cancel"):
                raise TimeoutError("cancel request timed out")
            raise AssertionError(path)

    monkeypatch.setattr(drain_guest, "Paperclip", TimeoutPaperclip)
    drain_guest.cancel_live_runs(12345, password_file, 10)
    out = capsys.readouterr().out
    assert "timed out after 5 seconds; the run may have stopped" in out
    assert "Could not cancel Paperclip run run-1" not in out
