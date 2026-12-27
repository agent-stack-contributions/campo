"""Check a host before a sandbox apply changes anything.

A cold apply runs for a long time, and some problems used to surface only near
its end: no access to /dev/kvm, a folder agents cannot use, too little memory
or disk, or a model route that does not answer. `./campo sandbox preflight NAME
FILE` runs these checks in seconds and changes nothing. `apply` runs the same
checks before it writes a journal or a snapshot.

Each check reuses the code the apply path already trusts: the folder rules in
`vault`, the folder notes in `file_checks`, the first-boot disk limit in `vm`,
and the model route probe in `lifecycle`. The checks that need running workers
(writing the outputs folder as each worker) live in the guest doctor, because
workers only exist after an apply.
"""

import grp
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from control_plane.sandbox import file_checks, settings, vault
from control_plane.sandbox.doctor_result import Result

if TYPE_CHECKING:
    from control_plane.sandbox.instance import Sandbox

# The first boot downloads the base image and builds the stack images. Keep the
# same limit `vm.Sandbox.boot` enforces, so preflight never passes a host that
# boot would then refuse.
FIRST_BOOT_FREE = 28 * 1024**3
# Lima runs the sandbox with QEMU on Linux; this is the emulator it starts.
QEMU = "qemu-system-x86_64"
GIB = 1024**3


def kvm_result(
    device: Path = Path("/dev/kvm"),
    system: str = sys.platform,
    machine: str = platform.machine(),
) -> Result:
    """Check that this login can open /dev/kvm.

    Joining the kvm group only applies to logins that start afterwards, which
    is the most common reason a fresh install fails late. Name that case.
    """
    service = "host kvm"
    # Campo's pinned sandbox VM runs x86-64 Ubuntu under KVM (see docs/sandbox.md);
    # macOS and arm64 hosts are not supported for `campo sandbox apply`.
    if system != "linux" or machine != "x86_64":
        return Result(
            service,
            str(device),
            False,
            f"this host is {system}/{machine}",
            "Run the sandbox on an x86-64 Linux host with KVM.",
        )
    if not device.exists():
        return Result(
            service,
            str(device),
            False,
            "the KVM device is missing",
            "Turn on hardware virtualisation in the firmware and load the kvm "
            "module (kvm_intel or kvm_amd).",
        )
    if os.access(device, os.R_OK | os.W_OK):
        return Result(service, str(device), True, "this login can use KVM")
    if _listed_in_group(device):
        return Result(
            service,
            str(device),
            False,
            "you are in the device's group, but this login started before you "
            "joined it",
            "Log out and back in (or reboot), then run preflight again.",
        )
    return Result(
        service,
        str(device),
        False,
        "this login cannot open the KVM device",
        "Add yourself to its group (sudo usermod -aG kvm $USER), log out and "
        "back in, then run preflight again.",
    )


def _listed_in_group(device: Path) -> bool:
    """True when /etc/group lists this user in the device's group."""
    try:
        group = grp.getgrgid(device.stat().st_gid)
    except (KeyError, OSError):
        return False
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    return bool(user) and user in group.gr_mem and group.gr_gid not in os.getgroups()


def tool_results(lima: str, system: str = sys.platform) -> list[Result]:
    """Check the programs apply starts: Lima, and QEMU on x86-64 Linux.

    On non-Linux hosts `kvm_result` already reports the unsupported host, so
    only check QEMU on Linux to avoid a redundant missing-binary error.
    """
    tools = [("lima", lima)] + ([("qemu", QEMU)] if system == "linux" else [])
    results = []
    for name, program in tools:
        found = shutil.which(program)
        results.append(
            Result(f"host {name}", program, True, found)
            if found
            else Result(
                f"host {name}",
                program,
                False,
                "not found on PATH",
                "Install the host tools listed in README.md, then run preflight again.",
            )
        )
    return results


def meminfo(path: Path = Path("/proc/meminfo")) -> dict[str, int]:
    """Read /proc/meminfo in bytes. Hosts without it return an empty table."""
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return {}
    table = {}
    for line in lines:
        name, _, value = line.partition(":")
        parts = value.split()
        if parts and parts[0].isdigit():
            table[name] = int(parts[0]) * 1024
    return table


def resource_results(
    vm: dict[str, Any],
    status: str | None,
    state: Path,
    cpus: int | None = None,
    memory: dict[str, int] | None = None,
) -> list[Result]:
    """Compare the VM size in the sandbox file with what the host can give.

    `status` is the Lima status, or None before the first boot. A running VM
    already holds its memory, so free memory is only noted when apply has to
    start the VM, and free disk is only checked before the first boot.
    """
    running, first_boot = status == "Running", status is None
    cpus = os.cpu_count() if cpus is None else cpus
    memory = meminfo() if memory is None else memory
    results = []
    if cpus is not None:
        # Overcommitting QEMU vCPUs beyond physical host CPUs starves Docker
        # builds and service startups (causing readiness timeouts on small hosts),
        # so require vm.cpus <= host CPUs rather than allowing vCPU overcommit.
        results.append(
            Result("host cpu", f"{cpus} CPUs", True, f"the VM asks for {vm['cpus']}")
            if cpus >= vm["cpus"]
            else Result(
                "host cpu",
                f"{cpus} CPUs",
                False,
                f"the VM asks for {vm['cpus']}",
                "Lower vm.cpus in the sandbox file.",
            )
        )
    wanted = vm["memory_gib"] * GIB
    total, available = memory.get("MemTotal"), memory.get("MemAvailable")
    if total is not None:
        # Only a VM larger than the host's memory blocks apply. QEMU takes
        # memory as the guest uses it, and a busy desktop often has less free
        # than the default VM size, so low free memory is a note, not a stop.
        subject = f"{total // GIB} GiB total"
        detail = f"the VM asks for {vm['memory_gib']} GiB"
        if not running and available is not None and available < wanted:
            detail += (
                f"; only {available // GIB} GiB is free now, so close other "
                "programs if the first start is slow"
            )
        results.append(
            Result("host memory", subject, True, detail)
            if total >= wanted
            else Result(
                "host memory",
                subject,
                False,
                detail,
                "Lower vm.memory_gib in the sandbox file.",
            )
        )
    if first_boot:
        # Before the first apply the state folder may not exist yet; its
        # nearest existing parent is on the filesystem it will be created on.
        while not state.exists() and state != state.parent:
            state = state.parent
        free = shutil.disk_usage(state).free
        subject = f"{free // GIB} GiB free in {state}"
        detail = f"the first boot needs {FIRST_BOOT_FREE // GIB} GiB"
        results.append(
            Result("host disk", subject, True, detail)
            if free >= FIRST_BOOT_FREE
            else Result(
                "host disk",
                subject,
                False,
                detail,
                "Free space on this filesystem, or point XDG_STATE_HOME at a "
                "larger one.",
            )
        )
    return results


def folder_results(config: dict[str, Any], state: Path, sandbox: str) -> list[Result]:
    """Check each shared folder as the host user Lima runs as.

    The rules are the ones apply enforces (`vault.folders` and
    `vault.require_mounts`) and the notes `campo sandbox files` prints.
    """
    try:
        folders = vault.folders(config, state)
        vault.require_mounts(folders, state, sandbox)
    except (ValueError, RuntimeError, OSError) as error:
        return [
            Result(
                "host folders",
                "files",
                False,
                str(error),
                "Create the folder, or fix the vault or files block in the "
                "sandbox file.",
            )
        ]
    results = []
    for kind, path in folders:
        warnings = [
            note.removeprefix("warning: ")
            for note in file_checks.notes(kind, path, state)
            if note.startswith("warning:")
        ]
        # A missing folder, or one Lima's user cannot open, fails the mount
        # late in apply. Entries agents cannot read, or low free space, are
        # worth fixing but don't stop the stack, so they stay notes.
        blocking = [
            note
            for note in warnings
            if note.endswith("Create it before applying.")
            or note.endswith("is not readable and writable here.")
        ]
        others = [note for note in warnings if note not in blocking]
        results.append(
            Result(
                f"host {kind}",
                str(path),
                False,
                " ".join(blocking),
                "Fix the folder on the host, then run preflight again.",
            )
            if blocking
            else Result(
                f"host {kind}",
                str(path),
                True,
                " ".join(others) or "Lima can share it",
            )
        )
    return results


def model_results(config: dict[str, Any]) -> list[Result]:
    """Ask every configured model route for its model, as apply does."""
    from control_plane.sandbox.lifecycle import preflight_models

    if not config.get("model") and not config.get("team"):
        return []
    try:
        preflight_models(config)
    except (RuntimeError, ValueError, OSError, KeyError) as error:
        return [
            Result(
                "model routes",
                "configured",
                False,
                str(error),
                "Start the model server or fix the model block, then run "
                "preflight again.",
            )
        ]
    return [Result("model routes", "configured", True, "every route answered")]


def hosted_tool_results(config: dict[str, Any]) -> list[Result]:
    """Check hosted tool grants and gateway readiness from the host."""
    from control_plane.sandbox import tool_preflight

    if not config.get("project_tools"):
        return []
    try:
        tool_preflight.check(config)
    except (RuntimeError, ValueError, OSError, KeyError) as error:
        return [
            Result(
                "hosted tools",
                "configured",
                False,
                str(error),
                "Fix the hosted tool gateway or grant keys, then run preflight again.",
            )
        ]
    return [Result("hosted tools", "configured", True, "every grant check passed")]


def host_results(lab: "Sandbox", config: dict[str, Any]) -> list[Result]:
    """Every check that blocks an apply, without the model routes."""
    results = [kvm_result(), *tool_results(lab.lima)]
    try:
        status = lab.instance_status()
    except (OSError, RuntimeError, subprocess.SubprocessError):
        # A missing Lima is reported by tool_results; size for a first boot.
        status = None
    vm = config.get("vm") or settings.DEFAULT_VM
    results += resource_results(vm, status, lab.state.parent)
    results += folder_results(config, lab.state.parent, lab.name)
    return results


def catalog_alias_result(error: ValueError) -> Result:
    """Show the shared model-plan validation error as a preflight result."""
    fix = (
        "Rename the model catalog key to the suggested slug."
        if isinstance(getattr(error, "alias", None), str)
        else "Quote the model catalog key and use the suggested valid slug."
    )
    return Result(
        "model catalog",
        "aliases",
        False,
        str(error),
        fix,
    )


def run(lab: "Sandbox", file: Path) -> None:
    """Print every check for the sandbox file; exit 1 when one fails."""
    from control_plane.sandbox import models, runner_memory
    from control_plane.sandbox.lifecycle import sandbox_settings

    try:
        config = sandbox_settings(lab, file)
    except models.CatalogAliasError as error:
        print(catalog_alias_result(error), flush=True)
        raise SystemExit(1) from None
    results = (
        host_results(lab, config) + model_results(config) + hosted_tool_results(config)
    )
    results += runner_memory.results(lab, config)
    for result in results:
        print(result, flush=True)
    failed = [result for result in results if not result.ok]
    if failed:
        raise SystemExit(1)
    print("Preflight passed. Apply can start.")


def require(lab: "Sandbox", config: dict[str, Any]) -> None:
    """Refuse an apply the host cannot finish. Apply checks models itself."""
    failed = [result for result in host_results(lab, config) if not result.ok]
    if failed:
        lines = "\n".join(str(result) for result in failed)
        raise RuntimeError(
            f"Preflight found problems; nothing was changed.\n{lines}\n"
            f"Run ./campo sandbox preflight {lab.name.removeprefix('campo-')} FILE "
            "after fixing them."
        )
