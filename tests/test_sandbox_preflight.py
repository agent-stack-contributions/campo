"""The pre-apply preflight and the per-worker outputs layout."""

import os
from pathlib import Path
from typing import Any

import pytest

from control_plane.sandbox import (
    cli,
    lifecycle,
    models,
    preflight,
    team,
    vault,
    worker_files,
)
from control_plane.sandbox.doctor_result import Result

GIB = 1024**3


def test_kvm_is_checked_on_linux_x86_only(tmp_path):
    result = preflight.kvm_result(tmp_path / "kvm", "darwin", "arm64")
    assert not result.ok
    assert "darwin/arm64" in str(result)


def test_missing_kvm_names_the_firmware_fix(tmp_path):
    result = preflight.kvm_result(tmp_path / "kvm", "linux", "x86_64")
    assert not result.ok
    assert "hardware virtualisation" in result.fix


def test_usable_kvm_passes(tmp_path):
    device = tmp_path / "kvm"
    device.write_text("")
    assert preflight.kvm_result(device, "linux", "x86_64").ok


def test_kvm_group_joined_after_login_asks_for_a_new_login(tmp_path, monkeypatch):
    device = tmp_path / "kvm"
    device.write_text("")
    monkeypatch.setattr("os.access", lambda *_args: False)
    monkeypatch.setattr(preflight, "_listed_in_group", lambda _device: True)
    result = preflight.kvm_result(device, "linux", "x86_64")
    assert not result.ok
    assert "Log out and back in" in result.fix

    monkeypatch.setattr(preflight, "_listed_in_group", lambda _device: False)
    assert "usermod -aG kvm" in preflight.kvm_result(device, "linux", "x86_64").fix


def test_missing_host_tools_fail_with_the_readme_fix(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    results = preflight.tool_results("limactl", "linux")
    assert [result.subject for result in results] == ["limactl", preflight.QEMU]
    assert not any(result.ok for result in results)
    # macOS uses Lima's own VZ driver, so QEMU isn't required there.
    assert len(preflight.tool_results("limactl", "darwin")) == 1


def test_meminfo_reads_bytes(tmp_path):
    info = tmp_path / "meminfo"
    info.write_text("MemTotal:       16384 kB\nMemAvailable:    2048 kB\nHuge: x\n")
    assert preflight.meminfo(info) == {
        "MemTotal": 16384 * 1024,
        "MemAvailable": 2048 * 1024,
    }
    assert preflight.meminfo(tmp_path / "absent") == {}


VM = {"cpus": 3, "memory_gib": 8}


def resources(status, tmp_path, cpus=8, total=16, available=12):
    memory = {"MemTotal": total * GIB, "MemAvailable": available * GIB}
    return {
        result.service: result
        for result in preflight.resource_results(VM, status, tmp_path, cpus, memory)
    }


def test_resources_fit_a_default_vm(tmp_path, monkeypatch):
    class Usage:
        free = preflight.FIRST_BOOT_FREE

    # Pin the free space: the check runner's disk may hold less than the limit.
    monkeypatch.setattr("shutil.disk_usage", lambda _path: Usage)
    results = resources(None, tmp_path)
    assert all(result.ok for result in results.values())
    assert set(results) == {"host cpu", "host memory", "host disk"}


def test_too_few_cpus_or_too_little_memory_fail(tmp_path):
    results = resources("Stopped", tmp_path, cpus=2, total=4)
    assert not results["host cpu"].ok
    assert not results["host memory"].ok
    # The disk limit applies to the first boot only.
    assert "host disk" not in results


def test_low_free_memory_is_a_note_not_a_failure(tmp_path):
    result = resources("Stopped", tmp_path, available=3)["host memory"]
    assert result.ok
    assert "only 3 GiB is free" in result.detail
    # A running VM already holds its memory.
    assert (
        "free" not in resources("Running", tmp_path, available=3)["host memory"].detail
    )


def test_first_boot_needs_the_boot_disk_limit(tmp_path, monkeypatch):
    class Usage:
        free = preflight.FIRST_BOOT_FREE - 1

    monkeypatch.setattr("shutil.disk_usage", lambda _path: Usage)
    # The state folder doesn't exist before the first apply.
    result = resources(None, tmp_path / "not" / "yet")["host disk"]
    assert not result.ok
    assert "28 GiB" in result.detail


def test_folders_must_exist_and_open_for_lima(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    config = {
        "files": {"inputs": str(tmp_path / "in"), "outputs": str(tmp_path / "out")}
    }
    (tmp_path / "out").mkdir()
    (result,) = preflight.folder_results(config, state, "campo-work")
    assert not result.ok
    assert "inputs folder is missing" in result.detail

    (tmp_path / "in").mkdir()
    results = preflight.folder_results(config, state, "campo-work")
    assert [(result.service, result.ok) for result in results] == [
        ("host inputs", True),
        ("host outputs", True),
    ]


def test_unreachable_entries_are_notes(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    inputs = tmp_path / "in"
    inputs.mkdir()
    secret = inputs / "secret.csv"
    secret.write_text("x")
    secret.chmod(0o600)
    config = {"files": {"inputs": str(inputs)}}
    (result,) = preflight.folder_results(config, state, "campo-work")
    assert result.ok
    assert "secret.csv" in result.detail


def test_model_routes_reuse_the_apply_probe(monkeypatch):
    assert preflight.model_results({}) == []

    def broken(_config):
        raise RuntimeError("The lead model route did not answer.")

    monkeypatch.setattr(lifecycle, "preflight_models", broken)
    (result,) = preflight.model_results({"model": {"name": "x"}})
    assert not result.ok
    assert "did not answer" in result.detail

    monkeypatch.setattr(lifecycle, "preflight_models", lambda _config: None)
    assert preflight.model_results({"model": {"name": "x"}})[0].ok


def fake_host(monkeypatch, *, kvm_ok):
    monkeypatch.setattr(
        preflight,
        "kvm_result",
        lambda: Result("host kvm", "/dev/kvm", kvm_ok, "", "Log in again."),
    )
    monkeypatch.setattr(preflight, "tool_results", lambda _lima: [])
    monkeypatch.setattr(preflight, "resource_results", lambda *_args: [])


def test_apply_stops_before_any_change(real_preflight, tmp_path, monkeypatch):
    lab = cli.Sandbox("unused-lima", tmp_path, "campo-test")
    monkeypatch.setattr(lab, "instance_status", lambda: None)
    fake_host(monkeypatch, kvm_ok=False)
    monkeypatch.setattr(preflight, "require", real_preflight)
    path = tmp_path / "work.yml"
    path.write_text(f"revision: {'a' * 40}\nvm: {{}}\n")
    with pytest.raises(RuntimeError, match="nothing was changed") as error:
        lifecycle.apply(lab, path)
    assert "FAIL host kvm" in str(error.value)
    assert not lab.state.exists()
    assert not lab.pending.exists()


def test_preflight_command_prints_every_check(tmp_path, monkeypatch, capsys):
    lab = cli.Sandbox("unused-lima", tmp_path, "campo-test")
    monkeypatch.setattr(lab, "instance_status", lambda: None)
    path = tmp_path / "work.yml"
    path.write_text(f"revision: {'a' * 40}\nvm: {{}}\n")
    fake_host(monkeypatch, kvm_ok=True)
    preflight.run(lab, path)
    assert "PASS host kvm" in capsys.readouterr().out

    fake_host(monkeypatch, kvm_ok=False)
    with pytest.raises(SystemExit):
        preflight.run(lab, path)
    out = capsys.readouterr().out
    assert "FAIL host kvm" in out
    assert "fix: Log in again." in out


def test_preflight_reports_a_bad_catalog_alias_as_a_result(tmp_path, capsys):
    lab = cli.Sandbox("unused-lima", tmp_path, "campo-test")
    path = tmp_path / "work.yml"
    path.write_text(
        f"revision: {'a' * 40}\n"
        "models:\n"
        "  gpt-6.3-astra:\n"
        "    name: qwen3:8b\n"
        "    port: 11434\n"
        "default_model: gpt-6.3-astra\n"
    )
    with pytest.raises(SystemExit):
        preflight.run(lab, path)
    out = capsys.readouterr().out
    assert "FAIL model catalog aliases" in out
    assert "gpt-6.3-astra" in out
    assert "gpt-6-3-astra" in out


def test_non_string_catalog_alias_result_asks_for_quoting():
    result = preflight.catalog_alias_result(models.CatalogAliasError(1))
    assert "quote" in result.detail.lower()
    assert "quote" in result.fix.lower()


def test_preflight_runs_without_lima_or_the_host_lock(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(preflight, "run", lambda lab, file: seen.append((lab, file)))
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr("sys.argv", ["campo", "sandbox", "preflight", "work", "w.yml"])
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    cli.main()
    ((lab, file),) = seen
    assert (lab.name, file) == ("campo-work", Path("w.yml"))
    # Read-only: it neither creates the state home nor takes the apply lock.
    assert not (tmp_path / "campo").exists()


def test_each_worker_gets_its_own_outputs_folder(tmp_path):
    environment: dict[str, str] = {}
    worker: dict[str, Any] = {"environment": environment, "volumes": []}
    vault.bind_worker(worker, [("outputs", tmp_path)], "slot-11001")
    assert environment["CAMPO_OUTPUT_HOME"] == "/opt/files/outputs/slot-11001"
    # Detaching outputs drops the folder name with the mount.
    vault.bind_worker(worker, [("inputs", tmp_path)], "slot-11001")
    assert "CAMPO_OUTPUT_HOME" not in environment


def test_lead_template_names_the_lead_folder():
    template = (
        cli.REPO
        / "components/agent-runtime/hermes/deploy/templates/hermes.compose.yml.j2"
    ).read_text()
    assert f"CAMPO_OUTPUT_HOME: {vault.output_home(vault.LEAD_OUTPUTS)}" in template


def test_doctor_writes_outputs_as_each_worker(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(worker_files, "container", lambda project, service: service)

    def docker(*args, **_kwargs):
        calls.append(args)
        if args[3] == "slot-11002":
            raise RuntimeError("Sandbox Docker exec failed with exit 4. cannot write")
        return ""

    monkeypatch.setattr(worker_files, "docker", docker)
    monkeypatch.setattr(team, "workers", lambda _private: ["slot-11001", "slot-11002"])
    assert worker_files.results({}, tmp_path) == []
    results = worker_files.results({"outputs": "/srv/out"}, tmp_path)
    assert [(result.subject, result.ok) for result in results] == [
        ("as lead", True),
        ("as slot-11001", True),
        ("as slot-11002", False),
    ]
    assert "cannot write" in results[2].detail
    # The probe runs as the worker's own user, never as root.
    assert all(call[:3] == ("exec", "--user", "hermes") for call in calls)


def test_worker_probe_script_uses_its_own_folder(tmp_path):
    import subprocess

    outputs = tmp_path / "outputs"
    (outputs / "lead").mkdir(parents=True)
    environment = dict(os.environ) | {
        "CAMPO_OUTPUTS": str(outputs),
        "CAMPO_OUTPUT_HOME": str(outputs / "slot-11001"),
    }
    # The script is Campo's own constant, run in a test folder.
    subprocess.run(  # noqa: S603
        ["/bin/sh", "-c", worker_files.PROBE_SCRIPT], env=environment, check=True
    )
    assert (outputs / "slot-11001").is_dir()
    assert not (outputs / "slot-11001" / ".campo-doctor").exists()
