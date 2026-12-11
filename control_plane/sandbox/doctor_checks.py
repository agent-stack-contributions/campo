"""The firewall and disk checks `campo sandbox doctor` reports on.

Doctor keeps the reporting, the exit code and the rest of its probes. These two live
here so neither module grows past the project's module-size limit. The firewall check
compares the live `campo_sandbox` table with the policy the sandbox saved, so an
operator can see when the rules on a guest no longer match its setting; the disk check
warns before a fixed-size guest fills up.
"""

import re
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from control_plane.sandbox import install
from control_plane.sandbox.release import PACKAGE_DIR

if TYPE_CHECKING:
    from control_plane.sandbox.doctor import Result

DISK_WARN_PERCENT = 90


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


def network_results(private: Path) -> list["Result"]:
    """Compare the live sandbox firewall table with the policy the sandbox saved."""
    from control_plane.sandbox.doctor import Result

    policy = install.network_policy(private)
    label = "internet access " + ("on" if policy == install.INTERNET else "off")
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


def disk_results() -> list["Result"]:
    """Warn when the guest disk is nearly full. Its size is fixed at creation."""
    from control_plane.sandbox.doctor import Result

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
