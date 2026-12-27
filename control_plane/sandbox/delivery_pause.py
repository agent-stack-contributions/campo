"""Stop the delivery timers while an apply changes the sandbox."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from control_plane.sandbox import install
from control_plane.sandbox.delivery import MERGE_TIMER, TIMER


@contextmanager
def paused(mode: str, directory: Path = Path("/etc/systemd/system")) -> Iterator[None]:
    """Keep the delivery timers stopped while an apply changes the sandbox.

    An update restarts the VM, which starts these timers again. Two minutes later they
    would give agents new work, and the steps that need idle agents would refuse. On
    normal exit, restart any timer unit that still exists so unchanged timers do not
    stay stopped after a no-op apply. A failed `upgrade` or `vault` apply leaves them
    stopped: the restore also waits for idle agents, and the restart it makes brings
    the timers back.
    """
    present = [name for name in (TIMER, MERGE_TIMER) if (directory / name).is_file()]
    if present:
        install.run("sudo", "systemctl", "stop", *present)
    try:
        yield
    except BaseException:
        still_present = [name for name in present if (directory / name).is_file()]
        if still_present and mode not in ("upgrade", "vault"):
            install.run("sudo", "systemctl", "start", *still_present)
        raise
    else:
        still_present = [name for name in present if (directory / name).is_file()]
        if still_present:
            install.run("sudo", "systemctl", "start", *still_present)
