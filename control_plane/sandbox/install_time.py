"""Set per-command time limits and derive waits for slow sandbox starts."""

import os
from dataclasses import dataclass

# Keep the previous guest command limit by default.
DEFAULT = 1800
# Leave time for service startup, but reject typos that would hang apply for days.
MINIMUM = 300
MAXIMUM = 7200
ENV = "CAMPO_INSTALL_TIMEOUT"
# Keep a subprocess from cutting off an inner wait before it reports its error.
OVERHEAD = 30


def seconds(value: str) -> int:
    number = (
        int(value) if value.isascii() and value.isdecimal() and len(value) <= 4 else 0
    )
    if not MINIMUM <= number <= MAXIMUM:
        raise ValueError(
            f"Choose an install timeout from {MINIMUM} to {MAXIMUM} seconds."
        )
    return number


@dataclass(frozen=True)
class Waits:
    total: int

    @property
    def service(self) -> int:
        # Preserve the default 900 s Compose wait, reserving time for other playbook work.
        return self.total // 2

    @property
    def plugin(self) -> int:
        # At 30 minutes this gives a cold Paperclip worker two minutes to initialize.
        return self.total // 15

    @property
    def hermes(self) -> int:
        # Preserve the default three-minute Zulip connection wait.
        return self.total // 10

    @property
    def dashboard(self) -> int:
        # Give Compose and a cold worker plus Dashboard headroom on busy or small VMs;
        # busy 3-vCPU hosts already take ~95s on a first slot start. Re-test cold
        # slot starts on a loaded VM before lowering this divider.
        return self.total // 10

    @property
    def capacity(self) -> int:
        # Cover optional stale-relay cleanup (OVERHEAD), volume init (2 * OVERHEAD),
        # and `compose up --wait` plus its outer buffer (dashboard + OVERHEAD) so
        # Paperclip never severs the capacity socket before capacity.py finishes.
        return self.dashboard + OVERHEAD * 4

    @property
    def settle(self) -> int:
        # Allow one cold slot start plus profile/plugin readiness before timing out
        # staffing; keep at least the previous 180 s floor for short test timeouts.
        return max(180, self.capacity + self.plugin)


def current() -> Waits:
    return Waits(seconds(os.environ.get(ENV, str(DEFAULT))))
