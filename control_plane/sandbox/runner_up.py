"""Bring an opted-in Runner VM back after `sandbox up` and report when it is offline."""

import sys
from typing import TYPE_CHECKING, Any

from control_plane.sandbox import runner_memory

if TYPE_CHECKING:
    from control_plane.sandbox.instance import Sandbox


def after_up(lab: "Sandbox", config: dict[str, Any]) -> None:
    """Bring the Runner VM back after `up`, for example when the host rebooted.

    The sandbox is already usable, so a Runner problem is printed and `up` still
    succeeds. The saved inputs and the opt-in stay, so a later `up` can try again.
    A VM that runs but never registered counts as online here, as it does for apply:
    the printed `create` command replaces it, and another `up` doesn't.
    """
    allowed = runner_memory.opted_in(config)
    if not allowed:
        return
    # A closed output pipe must not stop the Runner VM or fail `up`.
    with runner_memory.output_may_fail():
        try:
            if runner_memory.online(lab):
                return
            saved = runner_memory.load(lab)
            if saved is None:
                raise ValueError("No Runner inputs are saved for this sandbox.")
            if saved["repository"] not in allowed:
                raise ValueError(
                    f"The saved Runner inputs are for {saved['repository']}, which "
                    "actions.repositories no longer lists."
                )
            # `create` removes the old VM's folder before it reads every input, so
            # check them all first. This hashes the disk twice, which is worth it:
            # a missing file then changes nothing.
            runner_memory.verify(lab, saved)
            runner_memory.bring_back(lab, config)
        except runner_memory.ERRORS as error:
            print(
                "Warning: the sandbox is up, but Campo couldn't bring the Runner VM "
                f"back, so pull requests may wait for checks: {error}\n"
                f"Fix that, then run {runner_memory.create_command(lab)}",
                file=sys.stderr,
            )


def status_line(lab: "Sandbox", config: dict[str, Any]) -> str | None:
    """One line when an opted-in Runner VM isn't running, or None."""
    if not runner_memory.opted_in(config):
        return None
    try:
        if runner_memory.online(lab):
            return None
    except runner_memory.ERRORS as error:
        return f"Runner VM: could not read its state ({error})."
    offline = "Runner VM: offline, so pull requests wait for checks."
    if lab.pending.exists():
        # `up` refuses until then, and a release apply removes the VM on purpose.
        return f"{offline} Finish the apply or run recover first."
    name = lab.name.removeprefix("campo-")
    return f"{offline} Run ./campo sandbox up {name}"
