"""Exercise the filesystem behavior of the Hermes slot code shipped in the build."""

import runpy
import subprocess
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
PATCH = ROOT / "components/agent-runtime/hermes/image/hermes-managed-profile.patch"
LIFECYCLE = "hermes_cli/s6_profile_lifecycle.py"


def _slot_code(tmp_path, active, monkeypatch):
    subprocess.run(  # noqa: S603 -- checked-in source and synthetic inputs
        ["git", "apply", f"--include={LIFECYCLE}", str(PATCH)],  # noqa: S607 -- fixed Git executable
        cwd=tmp_path,
        check=True,
    )
    service = ModuleType("hermes_cli.service_manager")
    service.__dict__.update(
        S6ServiceManager=object,
        S6_SERVICE_PREFIX="fixture-",
        register_unregistered_profile_gateway=None,
    )
    files = ModuleType("utils.files")
    files.__dict__["atomic_write_text"] = None
    profiles = ModuleType("hermes_cli.profiles")
    profiles.__dict__["validate_profile_name"] = lambda profile: None
    for module in (service, files, profiles):
        monkeypatch.setitem(sys.modules, module.__name__, module)

    code = runpy.run_path(str(tmp_path / LIFECYCLE))
    recycle = code["recycle_managed_slot"]
    # The test's temporary active directory stands in for the worker's bind mount.
    monkeypatch.setitem(recycle.__globals__, "Path", lambda path: active)
    return recycle


def test_slot_retires_only_after_settlement_and_leaves_an_empty_mount(
    tmp_path, monkeypatch
):
    active = tmp_path / "active"
    archive = tmp_path / "retired"
    archive.mkdir()
    key = active / "profiles" / "first" / ".env"
    key.parent.mkdir(parents=True)
    key.write_text("synthetic credential")
    (active / "worker-state").write_text("synthetic previous state")
    recycle = _slot_code(tmp_path, active, monkeypatch)
    scrub_calls: list[str] = []

    assert not recycle(archive, "first", "retired", lambda: False, scrub_calls.append)
    assert key.is_file()
    assert not scrub_calls

    def scrub():
        scrub_calls.append("first")

    assert recycle(archive, "first", "retired", lambda: True, scrub)
    assert recycle(archive, "first", "retired", lambda: True, scrub)
    assert scrub_calls == ["first"]
    assert not list(active.iterdir())
    assert (archive / "first/profiles/first/.env").read_text() == "synthetic credential"

    second_key = active / "profiles" / "second" / ".env"
    second_key.parent.mkdir(parents=True)
    second_key.write_text("different synthetic credential")
    assert recycle(archive, "second", "running", lambda: True, scrub)
    assert not key.exists()
    assert second_key.is_file()
