"""Host and guest CPU, memory, and cgroup contention checks for `campo sandbox doctor`.

Reads `/proc/stat`, `/proc/pressure/*`, `/proc/meminfo`, and `/proc/vmstat` inside the
guest alongside active Paperclip run counts so operators can distinguish host
hypervisor or neighbor contention (high CPU steal or pressure with zero active runs) from
workload inside the VM. On Linux hosts, `Sandbox.doctor()` also forwards host cgroup v2
`cpu.stat` and `cpu.max` snapshots so enclosing account-slice CPU quotas are surfaced.
"""

import contextlib
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from control_plane.sandbox import sync_review
from control_plane.sandbox.doctor_result import Result
from control_plane.sandbox.services import ApiError

# Diagnostic thresholds and sampling window (tuned for read-only doctor runs):
# - STAT_SAMPLE_SECONDS = 0.25 keeps doctor under ~1 s while collecting ~25+ kernel
#   ticks per CPU so steal % isn't quantized to 0% or 100%; shorter windows miss jitter
#   and longer windows slow doctor down.
# - STEAL_FAIL_PERCENT = 15.0 tolerates brief hypervisor noise while catching sustained
#   host CPU starvation; lowering causes false alarms on shared hosts, raising hides
#   external contention.
# - PSI_FAIL_PERCENT = 25.0 checks Linux 60s `some` pressure averages so brief startup
#   bursts pass while sustained CPU or memory stalls fail cleanly.
# - CGROUP_THROTTLE_FAIL_PERCENT = 20.0 ignores occasional burst throttling while flagging
#   slices repeatedly capped by host CPU quotas.
# Before changing any threshold, test `tests/test_doctor_resources.py` plus live
# `campo sandbox doctor` output on both an idle healthy sandbox and a CPU-contended VM.
STEAL_FAIL_PERCENT = 15.0
PSI_FAIL_PERCENT = 25.0
CGROUP_THROTTLE_FAIL_PERCENT = 20.0
STAT_SAMPLE_SECONDS = 0.25

# Paperclip `GET /api/companies/{companyId}/heartbeat-runs?limit=200` contract (also
# queried by `control_plane/routing/router.py` and `control_plane/advisory/collect.py`):
# - `companyId` comes from `hermes-profile-policy.json` (`control_plane/sandbox/team.py`).
# - Paperclip returns a JSON list sorted newest-first where active work carries
#   status `"running"` or `"queued"`; `limit=200` covers concurrent runs in one call
#   without pagination. If Paperclip wraps the payload, renames those statuses, or
#   pushes live runs past 200 entries, `active_run_count` would under-count to 0 and
#   misattribute guest workload to host contention (non-list payloads fall back to None).
HEARTBEAT_RUN_LIMIT = 200
ACTIVE_RUN_STATUSES = frozenset({"running", "queued"})
MIN_PROC_STAT_FIELDS = 8
PROC_STAT_STEAL_INDEX = 7
KIB = 1024
GIB = 1024**3


def parse_proc_stat_cpu(text: str) -> tuple[int, int] | None:
    """Return `(total_ticks, steal_ticks)` from the aggregate `cpu` line."""
    for line in text.splitlines():
        parts = line.split()
        if parts and parts[0] == "cpu":
            raw = parts[1:]
            if len(raw) < MIN_PROC_STAT_FIELDS:
                return None
            values = [int(item) for item in raw]
            return sum(values), values[PROC_STAT_STEAL_INDEX]
    return None


def sample_cpu_steal(
    proc_root: Path = Path("/proc"), wait: Callable[[float], None] = time.sleep
) -> float | None:
    """Measure CPU steal percentage over a short `/proc/stat` sampling window."""
    stat_path = proc_root / "stat"
    try:
        first = parse_proc_stat_cpu(stat_path.read_text(encoding="utf-8"))
        wait(STAT_SAMPLE_SECONDS)
        second = parse_proc_stat_cpu(stat_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if first is None or second is None:
        return None
    total_delta = second[0] - first[0]
    steal_delta = max(0, second[1] - first[1])
    return (100.0 * steal_delta / total_delta) if total_delta > 0 else 0.0


def parse_psi_metrics(text: str) -> dict[str, tuple[float, float]]:
    """Parse `some`/`full` `(avg10, avg60)` pairs from a Linux PSI file."""
    metrics: dict[str, tuple[float, float]] = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] not in {"some", "full"}:
            continue
        fields = dict(item.split("=", 1) for item in parts[1:] if "=" in item)
        try:
            metrics[parts[0]] = (float(fields["avg10"]), float(fields["avg60"]))
        except (KeyError, ValueError):
            continue
    return metrics


def _read_psi(path: Path) -> dict[str, tuple[float, float]]:
    try:
        return parse_psi_metrics(path.read_text(encoding="utf-8"))
    except OSError:
        return {}


def read_meminfo(proc_root: Path = Path("/proc")) -> dict[str, int]:
    """Return key memory counters in bytes from `/proc/meminfo`."""
    wanted = {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}
    values: dict[str, int] = {}
    try:
        lines = (proc_root / "meminfo").read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for line in lines:
        name, _, rest = line.partition(":")
        if name not in wanted:
            continue
        parts = rest.split()
        if not parts:
            continue
        with contextlib.suppress(ValueError):
            values[name] = int(parts[0]) * KIB
    return values


def read_vmstat(proc_root: Path = Path("/proc")) -> tuple[int, int]:
    """Return cumulative `(pswpin, pswpout)` page counts from `/proc/vmstat`."""
    in_pages = 0
    out_pages = 0
    try:
        lines = (proc_root / "vmstat").read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0, 0
    for line in lines:
        parts = line.split()
        if len(parts) != 2:
            continue
        with contextlib.suppress(ValueError):
            if parts[0] == "pswpin":
                in_pages = int(parts[1])
            elif parts[0] == "pswpout":
                out_pages = int(parts[1])
    return in_pages, out_pages


def active_run_count(team_dir: Path) -> int | None:
    """Count running or queued Paperclip heartbeat runs, or `None` if unreachable."""
    try:
        session = sync_review.owner(team_dir)
        if session is None:
            return None
        paperclip, managed = session
        company_id = managed["companyId"]
        rows = paperclip.call(
            f"/api/companies/{company_id}/heartbeat-runs?limit={HEARTBEAT_RUN_LIMIT}"
        )
    except (ApiError, OSError, ValueError, KeyError, TypeError, RuntimeError):
        return None
    if not isinstance(rows, list):
        return None
    return sum(
        1
        for row in rows
        if isinstance(row, dict) and row.get("status") in ACTIVE_RUN_STATUSES
    )


def _format_psi(metrics: dict[str, tuple[float, float]]) -> str:
    some = metrics.get("some")
    if some is None:
        return "n/a"
    return f"some avg10={some[0]:.1f}% avg60={some[1]:.1f}%"


def guest_results(
    team_dir: Path,
    *,
    proc_root: Path = Path("/proc"),
    wait: Callable[[float], None] = time.sleep,
    count_runs: Callable[[Path], int | None] = active_run_count,
) -> list[Result]:
    """Check guest CPU steal, PSI pressure, memory, swap, and active run count."""
    if not (proc_root / "stat").is_file():
        return [
            Result(
                "resources",
                "guest contention",
                True,
                "Linux /proc metrics are unavailable on this platform",
                "Run doctor inside a running Linux sandbox guest to measure contention.",
                skipped=True,
            )
        ]

    steal = sample_cpu_steal(proc_root, wait)
    cpu_psi = _read_psi(proc_root / "pressure/cpu")
    mem_psi = _read_psi(proc_root / "pressure/memory")
    io_psi = _read_psi(proc_root / "pressure/io")
    active_runs = count_runs(team_dir)

    cpu_some_60 = cpu_psi.get("some", (0.0, 0.0))[1]
    steal_text = f"{steal:.1f}%" if steal is not None else "n/a"
    runs_text = str(active_runs) if active_runs is not None else "unknown"
    cpu_ok = (steal is None or steal < STEAL_FAIL_PERCENT) and not (
        cpu_some_60 >= PSI_FAIL_PERCENT and active_runs == 0
    )
    if cpu_ok:
        cpu_fix = ""
    elif (steal is not None and steal >= STEAL_FAIL_PERCENT) or active_runs == 0:
        cpu_fix = (
            "Host CPU steal or cgroup throttling outside the guest is starving the VM; "
            "inspect sibling workloads or enclosing host slice limits before blaming "
            "agent tasks."
        )
    else:
        cpu_fix = (
            "Reduce concurrent local sandbox jobs or inspect running Paperclip tasks."
        )
    cpu_result = Result(
        "resources",
        "cpu contention",
        cpu_ok,
        f"steal {steal_text}, cpu PSI {_format_psi(cpu_psi)}, "
        f"active Paperclip runs {runs_text}",
        cpu_fix,
    )

    mem = read_meminfo(proc_root)
    pswpin, pswpout = read_vmstat(proc_root)
    total_bytes = mem.get("MemTotal", 0)
    avail_bytes = mem.get("MemAvailable", 0)
    swap_total = mem.get("SwapTotal", 0)
    swap_used = max(0, swap_total - mem.get("SwapFree", 0))
    mem_some_60 = mem_psi.get("some", (0.0, 0.0))[1]
    mem_ok = mem_some_60 < PSI_FAIL_PERCENT
    if mem_ok:
        mem_fix = ""
    elif active_runs == 0:
        mem_fix = (
            "High memory pressure with zero active Paperclip runs indicates host-side "
            "memory pressure or background services; inspect host memory and sandbox RAM "
            "sizing."
        )
    else:
        mem_fix = (
            "Increase sandbox vm.memory_gib or reduce concurrent memory-heavy jobs."
        )
    mem_detail = (
        f"available {avail_bytes / GIB:.1f}/{total_bytes / GIB:.1f} GiB, "
        f"swap {swap_used / GIB:.1f}/{swap_total / GIB:.1f} GiB "
        f"(pswpin={pswpin}, pswpout={pswpout}), "
        f"memory PSI {_format_psi(mem_psi)}, io PSI {_format_psi(io_psi)}"
    )
    return [
        cpu_result,
        Result("resources", "memory pressure", mem_ok, mem_detail, mem_fix),
    ]


def _read_cgroup_kv(path: Path) -> dict[str, int]:
    values: dict[str, int] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for line in lines:
        parts = line.split()
        if len(parts) == 2:
            with contextlib.suppress(ValueError):
                values[parts[0]] = int(parts[1])
    return values


def _cgroup_slice_info(rel_path: str, cgroup_root: Path) -> dict[str, Any]:
    directory = cgroup_root / rel_path.lstrip("/")
    cpu_max = ""
    with contextlib.suppress(OSError):
        cpu_max = (directory / "cpu.max").read_text(encoding="utf-8").strip()
    return {
        "path": rel_path,
        "cpu_max": cpu_max,
        "cpu_stat": _read_cgroup_kv(directory / "cpu.stat"),
    }


def _enclosing_slice(rel_path: str) -> str | None:
    parts = [part for part in rel_path.strip("/").split("/") if part]
    for index in range(len(parts) - 2, -1, -1):
        if parts[index].endswith(".slice"):
            return "/" + "/".join(parts[: index + 1])
    return None


def read_host_cgroup(
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> dict[str, Any] | None:
    """Read Linux host cgroup v2 CPU stats for own and enclosing slice, or `None`."""
    try:
        lines = proc_cgroup.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    rel_path = next(
        (line.split("::", 1)[1].strip() for line in lines if "::" in line), None
    )
    if not rel_path or not (cgroup_root / rel_path.lstrip("/") / "cpu.stat").is_file():
        return None
    loadavg: list[float] | None = None
    with contextlib.suppress(OSError):
        loadavg = list(os.getloadavg())
    enclosing_path = _enclosing_slice(rel_path)
    return {
        "own": _cgroup_slice_info(rel_path, cgroup_root),
        "enclosing": (
            _cgroup_slice_info(enclosing_path, cgroup_root)
            if enclosing_path and enclosing_path != rel_path
            else None
        ),
        "cpus": os.cpu_count(),
        "loadavg": loadavg,
    }


def _throttle_percent(entry: dict[str, Any] | None) -> float | None:
    if not isinstance(entry, dict):
        return None
    stat = entry.get("cpu_stat")
    if not isinstance(stat, dict):
        return None
    periods = int(stat.get("nr_periods", 0))
    throttled = int(stat.get("nr_throttled", 0))
    return (100.0 * throttled / periods) if periods > 0 else 0.0


def host_cgroup_results(snapshot: dict[str, Any] | None) -> list[Result]:
    """Summarize host cgroup v2 throttling for Campo's slice and any enclosing slice."""
    if snapshot is None:
        return [
            Result(
                "host-resources",
                "cgroup cpu throttling",
                True,
                "host cgroup v2 metrics are unavailable on this platform",
                "Run doctor from a Linux host using cgroup v2 to inspect host slice limits.",
                skipped=True,
            )
        ]
    own = snapshot.get("own") or {}
    enclosing = snapshot.get("enclosing")
    own_pct = _throttle_percent(own)
    enclosing_pct = _throttle_percent(enclosing)
    own_high = own_pct is not None and own_pct >= CGROUP_THROTTLE_FAIL_PERCENT
    enc_high = (
        enclosing_pct is not None and enclosing_pct >= CGROUP_THROTTLE_FAIL_PERCENT
    )
    ok = not (own_high or enc_high)
    parts = [f"own slice {own.get('path', '/')} throttled {own_pct or 0.0:.1f}%"]
    if enclosing is not None:
        parts.append(
            f"enclosing slice {enclosing.get('path')} throttled {enclosing_pct or 0.0:.1f}%"
        )
    if snapshot.get("cpus") and snapshot.get("loadavg"):
        load = snapshot["loadavg"]
        parts.append(f"host CPUs={snapshot['cpus']} load={load[0]:.2f}/{load[1]:.2f}")
    if ok:
        fix = ""
    elif enc_high and not own_high:
        fix = (
            "The enclosing host account or user slice is CPU-throttled while Campo's "
            "own slice is within quota; raise the enclosing slice CPUQuota or stop "
            "competing host workloads."
        )
    else:
        fix = "Raise the host cgroup CPU quota or reduce competing CPU workloads."
    return [
        Result("host-resources", "cgroup cpu throttling", ok, ", ".join(parts), fix)
    ]


def results(private: Path, host_snapshot: dict[str, Any] | None = None) -> list[Result]:
    """Collect guest resource contention checks plus Linux host cgroup results if sent."""
    findings = guest_results(private / "team")
    if host_snapshot is not None:
        findings += host_cgroup_results(host_snapshot)
    return findings
