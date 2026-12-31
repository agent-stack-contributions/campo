"""Opt-in Forgejo Actions and exact-commit check results, per repository.

The sandbox YAML names the repositories that may run Forgejo Actions. The default is
none, so every repository keeps Actions off. Branch-protection gate fields do not
belong here: they stay in the operator's delivery policy, and forge.py only reads
them back.
"""

import json
import platform
import re
import sys
from pathlib import Path
from typing import Any

from control_plane.sandbox import settings

FILE = "actions-policy.json"
# The status the trusted job posts on the exact head commit. It is evidence only:
# Forgejo can't check who posted a status, so the verifier's approval is the gate.
CHECK = "campo/check"
# Advisory, runs on the admitted network lane, may report "not run".
ONLINE = "campo/security-online"
# Advisory plain-English check of the repository's Markdown. It never
# changes CHECK; the delivery policy may list it as a required context.
DOCS = "campo/docs"
# The Runner passes `actions.docs_check` to every job as this variable.
DOCS_SWITCH = "CAMPO_DOCS_CHECK"
WORKFLOWS = ".forgejo/workflows"
# Changing these changes what the check proves, so Forgejo must treat them as protected.
PROTECTED_PATTERN = ".forgejo/**"
LABELS = ("campo-offline", "campo-lan")
# Companion Runner VM sizing (A1 topology): defaults (2 vCPU, 4 GiB) and caps
# (3 vCPU, 8 GiB) keep the Runner VM below the main sandbox VM's 3-vCPU / 12-GiB
# footprint so both fit alongside host services without starving the workers.
# Before raising these bounds, re-check host RAM/CPU headroom with a live sandbox
# and testenv running simultaneously.
DEFAULT_RUNNER = {"cpus": 2, "memory_gib": 4}
ALIAS = re.compile(r"[a-z][a-z0-9-]{0,39}")


def parse(value: object) -> dict[str, Any]:
    """Validate the YAML `actions` key. Absent or empty repositories means off."""
    conf = settings.mapping(
        value, {"repositories", "runner", "docs_check", "size_check"}, "actions"
    )
    repositories = conf.get("repositories", [])
    if not isinstance(repositories, list):
        raise ValueError("actions.repositories must be a list of repository aliases")
    for alias in repositories:
        if not isinstance(alias, str) or not ALIAS.fullmatch(alias):
            raise ValueError(
                "actions.repositories entries use lowercase letters, digits and hyphens"
            )
    if len(set(repositories)) != len(repositories):
        raise ValueError("actions.repositories must not repeat an alias")
    runner = DEFAULT_RUNNER | settings.mapping(
        conf.get("runner", {}), {*DEFAULT_RUNNER, "capacity"}, "actions.runner"
    )
    # Bounds match the companion VM capacity budget documented on DEFAULT_RUNNER.
    settings.integer(runner["cpus"], 1, 3, "actions.runner.cpus")
    settings.integer(runner["memory_gib"], 2, 8, "actions.runner.memory_gib")
    if "capacity" in runner:
        settings.integer(runner["capacity"], 1, 3, "actions.runner.capacity")
    parsed: dict[str, Any] = {"repositories": list(repositories), "runner": runner}
    # Saved only when set, so an unchanged YAML keeps the saved policy that an
    # older release can still read.
    if "size_check" in conf:
        parsed["size_check"] = _size_check(conf["size_check"])
    if "docs_check" in conf:
        if not isinstance(conf["docs_check"], bool):
            raise ValueError("actions.docs_check must be true or false")
        parsed["docs_check"] = conf["docs_check"]
    return parsed


# 70 decimal KB (70,000 bytes) keeps pull requests focused enough to review and export
# cleanly before splitting modules, docs, or follow-up wiring into separate PRs. Decimal
# KB matches `wc -c` bytes scaled by 1000 in shell arithmetic and the status text.
# Raising this hides multi-concern PRs; lowering it triggers noisy warnings on normal
# slices. Keep this default aligned with all three Forgejo check workflows.
DEFAULT_SIZE_WARN_KB = 70


def _size_check(size: object) -> object:
    if size is not False:
        limits = settings.mapping(size, {"warn_kb", "fail_kb"}, "actions.size_check")
        for key, limit in limits.items():
            # The workflow multiplies KB by 1000 in signed shell arithmetic.
            settings.integer(limit, 1, (2**63 - 1) // 1000, f"actions.size_check.{key}")
        if "fail_kb" in limits and limits["fail_kb"] < limits.get(
            "warn_kb", DEFAULT_SIZE_WARN_KB
        ):
            raise ValueError("actions.size_check.fail_kb must be at least warn_kb")
    return size


def size_environment(conf: dict[str, Any] | None) -> dict[str, str]:
    """Only send overrides: workflows also run on existing Runners."""
    size = (conf or {}).get("size_check", {})
    if size is False:
        return {"CAMPO_SIZE_CHECK": "off"}
    return {f"CAMPO_SIZE_{key.upper()}": str(value) for key, value in size.items()}


def offline_capacity(size: dict[str, int]) -> int:
    # Budget 2 GiB for Linux, Docker and the network job, then one CPU and
    # 2 GiB per check (including up to 1 GiB for /tmp). Derived defaults cap
    # at 2 because 3 CPUs / 8 GiB is live-verified at capacity 2 and jobs
    # have no memory limits; operators who measure headroom can opt into 3
    # with actions.runner.capacity.
    if "capacity" in size:
        return size["capacity"]
    return min(2, max(1, min(size["cpus"], (size["memory_gib"] - 2) // 2)))


def docs_check(conf: dict[str, Any] | None) -> bool:
    """The plain-English docs check runs unless the YAML sets docs_check: false."""
    return bool((conf or {}).get("docs_check", True))


def require_runner_host(
    conf: dict[str, Any], system: str | None = None, machine: str | None = None
) -> dict[str, Any]:
    """Opting in needs the A1 Runner VM, which runs only on x86-64 Linux KVM."""
    system = sys.platform if system is None else system
    machine = platform.machine() if machine is None else machine
    if conf["repositories"] and (
        system != "linux" or machine not in ("x86_64", "AMD64")
    ):
        raise ValueError(
            "actions.repositories needs an x86-64 Linux host with KVM for the "
            "Runner VM; remove it on this host (macOS can't run Campo Actions)."
        )
    return conf


def save(private: Path, value: dict[str, Any] | None) -> None:
    """Persist the policy; a missing key saves the default, which turns Actions off."""
    settings.atomic_json(private / FILE, parse(value or {}))


def repositories(private: Path) -> frozenset[str]:
    path = private / FILE
    if not path.is_file():
        return frozenset()
    return frozenset(parse(json.loads(path.read_text()))["repositories"])


def opted_in(private: Path, alias: str) -> bool:
    return alias in repositories(private)


def audit_workflow(path: str, text: str) -> list[str]:
    """Offline-lane checks on a Campo Forgejo workflow file; returns the problems."""
    problems = []
    if not path.startswith(WORKFLOWS + "/"):
        problems.append(f"{path}: Campo workflows live in {WORKFLOWS}")
    for number, line in enumerate(text.splitlines(), 1):
        body = line.split("#", 1)[0]
        if re.match(r"\s*-?\s*uses\s*:", body):
            problems.append(
                f"{path}:{number}: remote actions are not allowed (no internet)"
            )
        label = re.match(r"\s*runs-on\s*:\s*\[?\s*['\"]?([\w.:/-]+)", body)
        if label and label.group(1).startswith("ubuntu-"):
            problems.append(f"{path}:{number}: {label.group(1)} is not a Campo label")
    return problems
