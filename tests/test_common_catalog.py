"""Tests for `control_plane.common`, `control_plane.catalog`, and layering."""

import os
import stat
import sys
from pathlib import Path

import pytest

from control_plane.catalog.pins import load_component_catalog, pinned_images, read_pins
from control_plane.common import constants, model_routes, yaml_io

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_read_yaml_rejects_duplicate_keys(tmp_path: Path) -> None:
    bad = tmp_path / "dup.yml"
    bad.write_text("a: 1\na: 2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        yaml_io.read_yaml(bad)


def test_atomic_write_text_and_private_once_enforce_0600(tmp_path: Path) -> None:
    target = tmp_path / "private" / "token"
    yaml_io.atomic_write_text(target, "first-secret\n", mode=0o600)
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    assert yaml_io.read_private(target) == "first-secret"

    assert yaml_io.write_private_once(target, "new-secret\n") is False
    assert yaml_io.read_private(target) == "first-secret"

    fresh = tmp_path / "private" / "fresh"
    assert yaml_io.write_private_once(fresh, "created-once\n") is True
    assert stat.S_IMODE(os.stat(fresh).st_mode) == 0o600
    assert yaml_io.read_private(fresh) == "created-once"


def test_xdg_helpers_respect_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    assert constants.xdg_state_dir("hosts", "vm-1") == (
        tmp_path / "state" / "campo" / "hosts" / "vm-1"
    )
    assert constants.xdg_config_dir() == tmp_path / "cfg" / "campo"


def test_model_routes_resolve_and_derive_quota_group(tmp_path: Path) -> None:
    key = tmp_path / "api.key"
    key.write_text("tok\n", encoding="utf-8")
    connections = {
        "gw": model_routes.connection(
            {
                "endpoint": "https://10.1.2.3:8443/v1",
                "transport": "responses",
                "api_key_file": "api.key",
            },
            tmp_path,
        )
    }
    resolved = model_routes.resolve_model(
        {"connection": "gw", "name": "gpt-5.4", "reasoning_effort": "high"},
        tmp_path,
        connections,
    )
    assert resolved["endpoint"] == "https://10.1.2.3:8443/v1"
    assert resolved["transport"] == "responses"
    assert resolved["api_key_file"] == str(key.absolute())
    assert model_routes.quota_group(resolved).startswith("qg-")


def test_catalog_pins_load_published_images() -> None:
    pins = read_pins(REPO_ROOT)
    assert "CAMPO_IMAGE_REGISTRY" in pins
    catalog = load_component_catalog(REPO_ROOT)
    assert "paperclip" in catalog
    images = pinned_images(REPO_ROOT)
    assert "paperclip-reporting-line@sha256:" in images["paperclip"]
    assert "hermes-managed@sha256:" in images["hermes_managed"]
    assert "postgres@" in images["paperclip_db"]


def test_routing_config_imports_without_sandbox() -> None:
    saved = {
        k: sys.modules.pop(k)
        for k in list(sys.modules)
        if k == "control_plane.sandbox" or k.startswith("control_plane.sandbox.")
    }
    try:
        from control_plane.routing import config as routing_config

        assert routing_config.TIERS == constants.SENIORITIES
        assert not any(
            m == "control_plane.sandbox" or m.startswith("control_plane.sandbox.")
            for m in sys.modules
        )
    finally:
        sys.modules.update(saved)
