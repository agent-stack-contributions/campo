"""Run host commands from the Campo checkout root."""

import subprocess
from typing import Any, BinaryIO

from control_plane.sandbox.release import ROOT

# Leave time to transfer large images on routine host or guest commands.
COMMAND_TIMEOUT = 2700


def command(
    args: list[str],
    *,
    capture: bool = False,
    data: bytes | None = None,
    source: BinaryIO | None = None,
    output: BinaryIO | None = None,
) -> bytes:
    return (
        execute(
            args,
            COMMAND_TIMEOUT,
            source=source,
            output=subprocess.PIPE if capture else output,
            data=data,
        )
        or b""
    )


def execute(  # noqa: PLR0913 -- keep subprocess streams independently configurable
    args: list[str],
    timeout: int,
    *,
    data: bytes | None,
    source: BinaryIO | None = None,
    output: Any = None,
    stderr: int | None = None,
) -> bytes | None:
    return subprocess.run(  # noqa: S603 -- fixed executables and argument lists, no shell
        args,
        cwd=ROOT,
        check=True,
        stdin=source,
        stdout=output,
        stderr=stderr,
        input=data,
        timeout=timeout,
    ).stdout
