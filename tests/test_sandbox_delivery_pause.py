"""Focused tests for `delivery_pause.paused` around unchanged, disabled, and guest applies."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest

from control_plane.sandbox import (
    delivery,
    delivery_pause,
    file_checks,
    guest,
    install,
    worker_parking,
)
from tests.test_sandbox_delivery import SERVICE, TIMER, fake_run, options


def test_paused_restarts_unchanged_timer_units_without_rewriting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    fake_run(monkeypatch, calls)
    opts = options(tmp_path)
    delivery.enable(tmp_path, opts)
    calls.clear()

    with delivery_pause.paused("model", tmp_path):
        delivery.enable(tmp_path, opts)

    assert not any(call[:2] == ["sudo", "tee"] for call in calls)
    assert calls[0] == ["sudo", "systemctl", "stop", TIMER]
    assert calls[-1] == ["sudo", "systemctl", "start", TIMER]


def test_paused_does_not_restart_removed_timer_units(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    fake_run(monkeypatch, calls)
    private = tmp_path / "private"
    private.mkdir()
    delivery.enable(tmp_path, options(tmp_path))
    calls.clear()

    with delivery_pause.paused("model", tmp_path):
        outcome = delivery.apply(None, private, directory=tmp_path)

    assert outcome == "disabled"
    assert not (tmp_path / SERVICE).exists()
    assert not (tmp_path / TIMER).exists()
    assert calls[0] == ["sudo", "systemctl", "stop", TIMER]
    assert not any(call[:3] == ["sudo", "systemctl", "start"] for call in calls)


def test_paused_skips_deleted_unit_on_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    fake_run(monkeypatch, calls)
    timer = tmp_path / TIMER
    merge_timer = tmp_path / delivery.MERGE_TIMER
    timer.touch()
    merge_timer.touch()

    def _unlink_and_fail() -> None:
        timer.unlink()
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError), delivery_pause.paused("model", tmp_path):
        _unlink_and_fail()

    assert calls == [
        ["sudo", "systemctl", "stop", TIMER, delivery.MERGE_TIMER],
        ["sudo", "systemctl", "start", delivery.MERGE_TIMER],
    ]


def test_guest_main_wraps_apply_sandbox_in_delivery_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    monkeypatch.setattr(install, "require_guest", lambda: None)
    monkeypatch.setattr(install, "require_installed", lambda: None)
    monkeypatch.setattr(file_checks, "require_guest_mounts", lambda *_a, **_k: None)
    monkeypatch.setattr(guest, "save_policies", lambda _req: None)
    monkeypatch.setattr(worker_parking, "finish", lambda *_a, **_k: None)

    @contextmanager
    def fake_paused(mode: str) -> Iterator[None]:
        events.append(f"pause:{mode}")
        try:
            yield
        finally:
            events.append(f"unpause:{mode}")

    monkeypatch.setattr(delivery_pause, "paused", fake_paused)
    apply_mock = Mock(side_effect=lambda *_a, **_k: events.append("apply"))
    monkeypatch.setattr(guest, "apply_sandbox", apply_mock)

    guest.main("upgrade", {"sandbox_name": "work"})
    assert events == ["pause:upgrade", "apply", "unpause:upgrade"]
    apply_mock.assert_called_once()
