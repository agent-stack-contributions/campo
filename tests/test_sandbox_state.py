"""The host sandbox record carries a version and migrates in order."""

import copy
import json

import pytest

from control_plane.sandbox import lifecycle, settings, state
from tests.test_sandbox_lifecycle import NEW, OLD, lab  # noqa: F401 (fixture)

# An M2-era record: no state_version and the VM base kept at the top level.
M2 = {
    "revision": OLD,
    "ports": {"paperclip": 3100},
    "instance_id": "original",
    "base": None,
    "model": None,
}


def test_missing_version_is_the_m2_layout_and_migrates_without_changing_behavior():
    before = copy.deepcopy(M2)
    migrated = state.migrate(M2)
    assert M2 == before  # the input is not mutated
    assert migrated["state_version"] == state.CURRENT
    assert migrated["vm"] == settings.DEFAULT_VM | {"base": None}
    assert "base" not in migrated
    assert settings.applied(migrated) == settings.applied(M2)
    m2_with_base = M2 | {"base": "/images/base.qcow2"}
    assert settings.applied(state.migrate(m2_with_base)) == settings.applied(
        m2_with_base
    )


def test_migrating_is_idempotent_and_a_noop_at_the_current_version():
    once = state.migrate(M2)
    assert state.migrate(once) == once
    assert state.migrate(once) is not once


def test_a_newer_version_is_refused():
    with pytest.raises(RuntimeError, match="written by a newer Campo; upgrade Campo"):
        state.migrate(M2 | {"state_version": 99})


@pytest.mark.parametrize("bad", ["2", 2.0, True, 0, None])
def test_a_malformed_version_is_refused(bad):
    with pytest.raises(ValueError, match="state_version"):
        state.migrate(M2 | {"state_version": bad})


def test_steps_run_in_order(monkeypatch):
    seen = []

    def step(n):
        def _run(raw):
            seen.append(n)
            return raw

        return _run

    monkeypatch.setattr(state, "CURRENT", 4)
    monkeypatch.setattr(
        state,
        "MIGRATIONS",
        {n: step(n) for n in (1, 2, 3)},
    )
    assert state.migrate({})["state_version"] == 4
    assert seen == [1, 2, 3]
    seen.clear()
    state.migrate({"state_version": 3})
    assert seen == [3]


def test_reading_migrates_in_memory_and_leaves_the_file_alone(lab):  # noqa: F811
    settings.atomic_json(lab.state, M2)
    on_disk = lab.state.read_text()
    assert lab.read()["state_version"] == state.CURRENT
    assert lab.state.read_text() == on_disk


def test_apply_persists_the_new_version_after_keeping_a_backup(lab, tmp_path):  # noqa: F811
    settings.atomic_json(lab.state, M2)
    original = lab.state.read_text()
    proposal = tmp_path / "sandbox.yaml"
    proposal.write_text(f'revision: "{OLD}"\n')
    lifecycle.apply(lab, proposal)
    assert json.loads(lab.state.read_text())["state_version"] == state.CURRENT
    backup = lab.state.with_name(lab.state.name + ".v1.bak")
    assert backup.read_text() == original
    # The backup is written once: later applies at the current version leave it.
    backup.write_text("sentinel")
    lifecycle.apply(lab, proposal)
    assert backup.read_text() == "sentinel"
    assert not list(tmp_path.glob("*.v2.bak"))


def test_recovery_keeps_the_saved_layout_until_an_apply_succeeds(lab, monkeypatch):  # noqa: F811
    monkeypatch.setattr(lab, "run", lambda *args, **kwargs: None)
    settings.atomic_json(lab.state, M2)
    lab.pending.write_text(json.dumps({"mode": "model", "target": M2}))
    lifecycle.recover_snapshot(lab, "campo-" + "a" * 32)
    saved = json.loads(lab.state.read_text())
    assert "state_version" not in saved
    assert saved["recovery_snapshot"] == "campo-" + "a" * 32
