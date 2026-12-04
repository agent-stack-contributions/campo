"""Shared fixtures for the Campo test suite."""

import pytest

from campo_app.sandbox import cache, install


@pytest.fixture
def guest(tmp_path, monkeypatch):
    root = tmp_path / "source"
    root.mkdir()
    monkeypatch.setattr(install, "ROOT", root)
    monkeypatch.setattr(install, "HOME", tmp_path)
    monkeypatch.setattr(install, "PRIVATE", tmp_path / "private")
    monkeypatch.setattr(install, "STATE", tmp_path / "stack")
    monkeypatch.setattr(cache, "PREPARED", tmp_path / "prepared")
    monkeypatch.setattr(cache, "input_digest", lambda _source: "current")
    monkeypatch.setattr(install, "require_guest", lambda: None)
    monkeypatch.setenv("CAMPO_REQUIRE_PREPARED", "1")
    monkeypatch.setenv("CAMPO_INSTANCE_ID", "new-instance")
    cache.PREPARED.mkdir()
    return tmp_path
