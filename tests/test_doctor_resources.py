"""Tests for host and guest CPU, memory, and cgroup contention checks."""

import json
from pathlib import Path
from types import SimpleNamespace

from control_plane.sandbox import cli, doctor, doctor_resources, sync_review


def _write_proc_fixture(
    proc: Path,
    *,
    stat_first: str,
    cpu_psi: str = "some avg10=1.20 avg60=0.80 avg300=0.40 total=100\n",
    mem_psi: str = (
        "some avg10=0.50 avg60=0.30 avg300=0.10 total=10\n"
        "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
    ),
) -> None:
    io_psi = (
        "some avg10=0.20 avg60=0.10 avg300=0.05 total=5\n"
        "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
    )
    meminfo = (
        "MemTotal:       16777216 kB\n"
        "MemAvailable:   12582912 kB\n"
        "SwapTotal:       2097152 kB\n"
        "SwapFree:        2097152 kB\n"
    )
    (proc / "pressure").mkdir(parents=True, exist_ok=True)
    (proc / "stat").write_text(stat_first, encoding="utf-8")
    (proc / "pressure/cpu").write_text(cpu_psi, encoding="utf-8")
    (proc / "pressure/memory").write_text(mem_psi, encoding="utf-8")
    (proc / "pressure/io").write_text(io_psi, encoding="utf-8")
    (proc / "meminfo").write_text(meminfo, encoding="utf-8")
    (proc / "vmstat").write_text("pswpin 4\npswpout 8\n", encoding="utf-8")


def test_guest_resources_pass_when_healthy(tmp_path):
    proc = tmp_path / "proc"
    _write_proc_fixture(proc, stat_first="cpu  100 0 50 850 0 0 0 0 0 0\n")

    def advance(_seconds: float) -> None:
        (proc / "stat").write_text("cpu  120 0 60 1000 0 0 0 2 0 0\n", encoding="utf-8")

    results = doctor_resources.guest_results(
        tmp_path, proc_root=proc, wait=advance, count_runs=lambda _: 0
    )
    assert all(item.ok and not item.skipped for item in results)
    assert all(item.fix == "" for item in results)
    assert [item.subject for item in results] == ["cpu contention", "memory pressure"]
    assert "active Paperclip runs 0" in results[0].detail
    assert "available 12.0/16.0 GiB" in results[1].detail


def test_guest_resources_fail_on_high_cpu_steal(tmp_path):
    proc = tmp_path / "proc"
    _write_proc_fixture(proc, stat_first="cpu  100 0 50 850 0 0 0 0 0 0\n")

    def advance(_seconds: float) -> None:
        (proc / "stat").write_text("cpu  110 0 55 885 0 0 0 50 0 0\n", encoding="utf-8")

    cpu_res, mem_res = doctor_resources.guest_results(
        tmp_path, proc_root=proc, wait=advance, count_runs=lambda _: 0
    )
    assert not cpu_res.ok
    assert "steal 50.0%" in cpu_res.detail
    assert "outside the guest" in cpu_res.fix
    assert mem_res.ok
    assert mem_res.fix == ""


def test_guest_resources_distinguish_psi_by_active_runs(tmp_path):
    proc = tmp_path / "proc"
    _write_proc_fixture(
        proc,
        stat_first="cpu  100 0 50 850 0 0 0 0 0 0\n",
        cpu_psi="some avg10=40.00 avg60=32.50 avg300=12.00 total=500\n",
        mem_psi="some avg10=35.00 avg60=28.00 avg300=10.00 total=200\n",
    )

    cpu_idle, mem_idle = doctor_resources.guest_results(
        tmp_path, proc_root=proc, wait=lambda _: None, count_runs=lambda _: 0
    )
    assert not cpu_idle.ok
    assert "outside the guest" in cpu_idle.fix
    assert not mem_idle.ok
    assert "host-side memory pressure" in mem_idle.fix

    cpu_busy, mem_busy = doctor_resources.guest_results(
        tmp_path, proc_root=proc, wait=lambda _: None, count_runs=lambda _: 2
    )
    assert cpu_busy.ok
    assert not mem_busy.ok
    assert "vm.memory_gib" in mem_busy.fix


def test_guest_resources_skip_without_linux_proc(tmp_path):
    results = doctor_resources.guest_results(tmp_path, proc_root=tmp_path / "missing")
    assert len(results) == 1
    assert results[0].ok
    assert results[0].skipped


def test_host_cgroup_detects_enclosing_slice_throttling(tmp_path):
    proc_cg = tmp_path / "self_cgroup"
    proc_cg.write_text("0::/user.slice/user-1000.slice/session-1.scope\n")
    cg_root = tmp_path / "cgroup"
    own_dir = cg_root / "user.slice/user-1000.slice/session-1.scope"
    enc_dir = cg_root / "user.slice/user-1000.slice"
    own_dir.mkdir(parents=True)
    enc_dir.mkdir(parents=True, exist_ok=True)
    (own_dir / "cpu.stat").write_text("nr_periods 100\nnr_throttled 1\n")
    (own_dir / "cpu.max").write_text("max 100000\n")
    (enc_dir / "cpu.stat").write_text("nr_periods 100\nnr_throttled 45\n")
    (enc_dir / "cpu.max").write_text("400000 100000\n")

    snapshot = doctor_resources.read_host_cgroup(proc_cg, cg_root)
    assert snapshot is not None
    (finding,) = doctor_resources.host_cgroup_results(snapshot)
    assert not finding.ok
    assert "own slice /user.slice/user-1000.slice/session-1.scope throttled 1.0%" in (
        finding.detail
    )
    assert "enclosing slice /user.slice/user-1000.slice throttled 45.0%" in (
        finding.detail
    )
    assert "enclosing host account or user slice" in finding.fix


def test_host_cgroup_returns_none_without_v2_and_skips(tmp_path):
    assert doctor_resources.read_host_cgroup(tmp_path / "missing", tmp_path) is None
    (skipped,) = doctor_resources.host_cgroup_results(None)
    assert skipped.ok
    assert skipped.skipped


def test_cli_forwards_host_cgroup_and_guest_doctor_evaluates_it(tmp_path, monkeypatch):
    lab = cli.Sandbox("limactl", tmp_path, "campo-fixture")
    monkeypatch.setattr(lab, "instance_status", lambda: "Running")
    monkeypatch.setattr(lab, "read", lambda: {})
    monkeypatch.setattr(lab, "supports_doctor", lambda source: True)
    monkeypatch.setattr(lab, "_show_recovery", lambda source, config: None)
    monkeypatch.setattr(lab, "source", lambda config: "/src")
    sample = {
        "own": {
            "path": "/user.slice/campo.scope",
            "cpu_stat": {"nr_periods": 50, "nr_throttled": 0},
        },
        "enclosing": {
            "path": "/user.slice/user-1000.slice",
            "cpu_stat": {"nr_periods": 50, "nr_throttled": 0},
        },
        "cpus": 8,
        "loadavg": [0.5, 0.4, 0.3],
    }
    monkeypatch.setattr(doctor_resources, "read_host_cgroup", lambda: sample)
    sent = []

    def guest(*_args, **kwargs):
        sent.append(json.loads(kwargs["data"]))
        return b""

    monkeypatch.setattr(lab, "guest", guest)
    lab.doctor()
    assert sent == [{"host_resources": sample}]

    monkeypatch.setattr(
        doctor_resources,
        "guest_results",
        lambda _team_dir: [doctor.Result("resources", "cpu contention", True, "ok")],
    )
    findings = doctor_resources.results(tmp_path, sent[0]["host_resources"])
    assert [item.service for item in findings] == ["resources", "host-resources"]
    assert all(item.ok for item in findings)
    assert findings[1].fix == ""


def test_active_run_count_handles_contract_mismatch_and_unknown_psi(
    tmp_path, monkeypatch
):
    fake_api = SimpleNamespace(call=lambda _path: {"items": []})
    monkeypatch.setattr(
        sync_review, "owner", lambda _dir: (fake_api, {"companyId": "c1"})
    )
    assert doctor_resources.active_run_count(tmp_path) is None

    proc = tmp_path / "proc"
    _write_proc_fixture(
        proc,
        stat_first="cpu  100 0 50 850 0 0 0 0 0 0\n",
        cpu_psi="some avg10=40.00 avg60=32.50 avg300=12.00 total=500\n",
    )
    cpu_res, _mem_res = doctor_resources.guest_results(
        tmp_path, proc_root=proc, wait=lambda _: None, count_runs=lambda _: None
    )
    assert cpu_res.ok
    assert cpu_res.fix == ""
    assert "active Paperclip runs unknown" in cpu_res.detail
