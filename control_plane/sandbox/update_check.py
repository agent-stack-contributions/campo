"""Refuse a commit unless its newest `campo/check` result is `success`.

The planned `campo sandbox update` command asks this before it applies merged work to
the sandbox. The result comes from the sandbox's own Forgejo, so it could be forged from
inside. It is evidence of quality and never permission to change the host.
"""

import json
from typing import TYPE_CHECKING

from control_plane.sandbox.handoff import name, oid

if TYPE_CHECKING:
    from control_plane.sandbox.instance import Sandbox


def require_passing_check(lab: "Sandbox", alias: str, commit: str) -> None:
    """Return only when the newest `campo/check` on this exact commit is `success`."""
    oid(commit)
    record = lab.repository_state / (name(alias) + ".json")
    if not record.is_file():
        raise ValueError(f"Import {alias} before reading its check result.")
    binding = json.loads(record.read_text())
    if not binding["ready"]:
        raise ValueError(f"Finish importing {alias} before reading its check result.")
    result = json.loads(lab.repo("check", alias, commit, binding["operation"]))
    if result["commit"] != commit:
        raise RuntimeError("The check result does not match the requested commit.")
    state = result["check"]
    if state is None:
        raise RuntimeError(
            f"{alias} has no campo/check result for {commit}. A result on another "
            "commit doesn't count. Open the Forgejo run for this commit."
        )
    if state != "success":
        raise RuntimeError(
            f"campo/check for {alias} at {commit} is {state}, not success. "
            "Open the Forgejo run for this commit."
        )
