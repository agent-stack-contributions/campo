"""Start the pinned Pueue daemon and prepare the shared CPU group before use."""

import os
import signal
import subprocess
import time
from pathlib import Path

CHANNEL = Path("/run/campo-jobs")
CONFIG = "/etc/campo-pueue.yml"
READY = CHANNEL / "ready"
CLIENT = ("/usr/local/bin/pueue", "-c", CONFIG)


def command(*args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(  # noqa: S603 -- only fixed Pueue commands below
        [*CLIENT, *args], check=check, capture_output=True, timeout=4
    )


def setup(daemon: subprocess.Popen[bytes]) -> None:
    # The daemon creates the socket and authentication secret during startup.
    # Probe its own CLI before touching the queue; Compose cannot initialize a
    # named Pueue group before the daemon accepts requests.
    deadline = time.monotonic() + 20
    while daemon.poll() is None and time.monotonic() < deadline:
        if command("status", "--json", check=False).returncode == 0:
            break
        time.sleep(0.1)
    else:
        raise RuntimeError("Pueue did not start within 20 seconds.")
    command("group", "add", "cpu", check=False)
    command("parallel", "1", "-g", "cpu")
    (CHANNEL / "secret").chmod(0o640)
    (CHANNEL / "pueue.sock").chmod(0o660)


def main() -> None:
    os.umask(0o077)
    READY.unlink(missing_ok=True)
    with subprocess.Popen(  # noqa: S603 -- pinned local binary with a fixed config
        ["/usr/local/bin/pueued", "-c", CONFIG]
    ) as daemon:
        signal.signal(signal.SIGTERM, lambda *_: daemon.terminate())
        signal.signal(signal.SIGINT, lambda *_: daemon.terminate())
        try:
            setup(daemon)
            READY.touch()
            raise SystemExit(daemon.wait())
        finally:
            READY.unlink(missing_ok=True)
            if daemon.poll() is None:
                daemon.terminate()


if __name__ == "__main__":
    main()
