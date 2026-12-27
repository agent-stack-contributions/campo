"""The firewall, disk and run timeout checks `campo sandbox doctor` reports on.

Doctor keeps the reporting, the exit code and the rest of its probes. These checks live
here so neither module grows past the project's module-size limit. The firewall check
compares the live `campo_sandbox` table with the policy the sandbox saved, so an
operator can see when the rules on a guest no longer match its setting; the disk check
warns before a fixed-size guest fills up.
"""

import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from control_plane.sandbox import guest_network, install
from control_plane.sandbox.doctor_result import Result
from control_plane.sandbox.held_runs import held_drain
from control_plane.sandbox.release import PACKAGE_DIR
from control_plane.sandbox.services import Api, run_timeout_of

DISK_WARN_PERCENT = 90


def hold_results(paperclip: Api) -> list[Result]:
    """Report a hold on new runs. Doctor does not run as part of an update."""
    if held_drain(paperclip) is None:
        return []
    return [
        Result(
            "paperclip",
            "new runs",
            False,
            "held, so no new run starts",
            "If no update is running, run `./campo sandbox recover NAME`.",
        )
    ]


def _normalize_nft(text: str) -> str:
    """Strip live nftables counters and canonical expansions before comparing rules."""
    flattened = " ".join(text.split())
    flattened = re.sub(r"\bcounter packets \d+ bytes \d+\b", "counter", flattened)
    flattened = re.sub(
        r"\breject with icmpv?6? port-unreachable\b", "reject", flattened
    )
    return re.sub(r"\bpriority filter - (\d+);", r"priority -\1;", flattened)


def policy_lines(policy: str) -> list[str]:
    """The rule lines a saved policy file should put in the live firewall table."""
    lines = []
    for line in (
        (install.ROOT / PACKAGE_DIR / install.POLICY_FILES[policy])
        .read_text()
        .splitlines()
    ):
        stripped = _normalize_nft(line)
        if not stripped or stripped.startswith("#"):
            continue
        lines.append(stripped)
    return lines


def network_results(private: Path) -> list[Result]:
    """Compare the live sandbox firewall table with the policy the sandbox saved."""
    policy = install.network_policy(private)
    label = "internet access " + ("on" if policy == install.INTERNET else "off")
    if policy == guest_network.SPLIT:
        label = "internet access limited to the research bridge"
    fix = "Run `./campo sandbox apply NAME` on the host to rewrite the firewall."
    try:
        live = install.run(
            "sudo", "nft", "list", "table", "inet", "campo_sandbox", capture=True
        )
    except (OSError, subprocess.SubprocessError):
        live = None
    if live is None:
        return [
            Result(
                "firewall",
                "sandbox rules",
                False,
                f"the sandbox firewall table is missing ({label})",
                fix,
            )
        ]
    flattened = _normalize_nft(live)
    missing = [line for line in policy_lines(policy) if line not in flattened]
    detail = (
        f"{label}; the live rules match the saved policy"
        if not missing
        else f"{label}; the live rules differ from the saved policy"
    )
    return [Result("firewall", "sandbox rules", not missing, detail, fix)]


def disk_results() -> list[Result]:
    """Warn when the guest disk is nearly full. Its size is fixed at creation."""
    try:
        usage = shutil.disk_usage("/")
    except OSError as error:
        return [Result("disk", "free space", True, str(error), "", skipped=True)]
    percent = round(usage.used * 100 / usage.total)
    return [
        Result(
            "disk",
            "free space",
            percent < DISK_WARN_PERCENT,
            f"{percent}% of {usage.total // 2**30} GiB used",
            "Free space, or rebuild the sandbox with a larger vm.disk_gib.",
        )
    ]


def run_timeout_results(agents: Sequence[dict[str, Any]]) -> list[Result]:
    results = []
    for agent in agents:
        if agent.get("lifecycleState") != "ready" or not (
            agent.get("adapterConfig") or {}
        ).get("managedProfile"):
            continue
        subject = f"run timeout for {agent['name']} ({agent['id']})"
        timeout = run_timeout_of(agent)
        if timeout is None:
            results.append(
                Result(
                    "paperclip",
                    subject,
                    False,
                    "no valid saved limit; adapter fallback",
                    "Set Timeout (seconds) in the agent's Paperclip adapter settings.",
                )
            )
        else:
            results.append(Result("paperclip", subject, True, f"{timeout} s"))
    return results
