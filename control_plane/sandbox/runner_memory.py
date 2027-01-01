"""Remember what `runner create` was given, so Campo can create the Runner VM again.

A release apply removes the Runner VM and a host reboot stops it for good, because its
systemd unit is transient. Nothing can merge until `apply` or `up` brings it back. The
inputs are files on this host, so they are remembered in a file beside the sandbox
record. They stay out of the record itself, which apply rewrites and older releases
read. Its name doesn't end in `.json`, so it is never listed as a sandbox.
"""

import argparse
import io
import json
import os
import select
import shlex
import subprocess
import sys
import tarfile
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import TYPE_CHECKING, Any

from control_plane.sandbox import (
    runner_pins,
    runner_vm,
    sealed_disk,
    settings,
    testenv,
)
from control_plane.sandbox.doctor_result import Result

if TYPE_CHECKING:
    from control_plane.sandbox.cli import Sandbox

FILES = ("disk", "runner_binary", "images")
FIELDS = ("repository", *FILES, "check_image_id", "base_image_id")
# IndexError is an empty SHA-256 file; TarError is a damaged image archive.
ERRORS = (
    OSError,
    RuntimeError,
    ValueError,
    KeyError,
    IndexError,
    tarfile.TarError,
    subprocess.SubprocessError,
)


def path(lab: "Sandbox") -> Path:
    return lab.state.with_suffix(f".{lab.read()['instance_id']}.runner-inputs")


def load(lab: "Sandbox") -> dict[str, str] | None:
    if not lab.state.is_file() or not lab.read().get("instance_id"):
        return None
    if not path(lab).is_file():
        return None
    try:
        value = json.loads(path(lab).read_text())
        if not isinstance(value, dict) or not all(
            isinstance(value.get(field), str) for field in FIELDS
        ):
            raise ValueError(f"expected text values for {', '.join(FIELDS)}")
    except ValueError as error:
        raise ValueError(
            f"The remembered Runner inputs in {path(lab)} are invalid: {error}"
        ) from error
    return value


def remember(lab: "Sandbox", args: argparse.Namespace) -> None:
    value = {field: str(getattr(args, field)) for field in FIELDS}
    value |= {field: str(Path(value[field]).resolve()) for field in FILES}
    settings.atomic_json(path(lab), value)


def remember_or_warn(lab: "Sandbox", args: argparse.Namespace) -> None:
    """The VM is already online, so failing to save its inputs only warns."""
    try:
        remember(lab, args)
    except OSError as error:
        name = lab.name.removeprefix("campo-")
        print(
            f"Warning: the Runner VM is online, but its inputs weren't saved: {error}\n"
            "The next apply may refuse or use older inputs. Fix that, then run "
            f"./campo sandbox runner create {name} again.",
            file=sys.stderr,
        )


def create_command(lab: "Sandbox") -> str:
    """The `runner create` command, with the remembered arguments when readable."""
    words = ["./campo", "sandbox", "runner", "create", lab.name.removeprefix("campo-")]
    try:
        saved = load(lab)
    except ERRORS:
        saved = None
    if saved is None:
        return (
            f"{shlex.join(words)} REPOSITORY DISK --runner-binary FILE --images FILE "
            "--check-image-id ID --base-image-id ID (replace the words in capitals)"
        )
    try:
        image = check_image(saved)
    except ERRORS:
        image = saved["check_image_id"]
    words += [saved["repository"], saved["disk"]]
    for field in ("runner_binary", "images", "check_image_id", "base_image_id"):
        value = image if field == "check_image_id" else saved[field]
        words += [f"--{field.replace('_', '-')}", value]
    return shlex.join(words)


def forget(lab: "Sandbox") -> None:
    if lab.state.is_file() and lab.read().get("instance_id"):
        path(lab).unlink(missing_ok=True)


def opted_in(config: dict[str, Any]) -> list[str]:
    return list((config.get("actions") or {}).get("repositories", []))


def check_image(saved: dict[str, str]) -> str:
    """The catalog's pinned check image, so a pin bump only needs a new archive."""
    pinned = runner_pins.pinned_check_image(runner_vm.CHECK_PIN) or ""
    wanted = pinned if runner_pins.IMAGE_ID.fullmatch(pinned) else None
    return runner_vm.check_image_id(wanted or saved["check_image_id"])


def verify(lab: "Sandbox", saved: dict[str, str]) -> None:
    """Fail on anything `runner create` would refuse, before a VM is removed."""
    for field in FILES:
        if not Path(saved[field]).is_file():
            raise ValueError(f"The remembered {field} is missing: {saved[field]}")
    ids = {"campo-offline": check_image(saved), "campo-lan": saved["base_image_id"]}
    if not runner_vm.IMAGE_ID.fullmatch(ids["campo-lan"]):
        raise ValueError("Use a full runner base image ID such as sha256:<64 hex>.")
    try:
        runner_pins.image_tags(Path(saved["images"]), ids)
    except (TypeError, AttributeError) as error:
        # A manifest of the wrong shape.
        raise ValueError(f"{saved['images']} is not a docker save archive.") from error
    pin = runner_vm.runner_pin()
    if runner_pins.sha256(Path(saved["runner_binary"])) != pin["sha256"]:
        raise ValueError(
            f"{saved['runner_binary']} is not forgejo-runner {pin['version']}."
        )
    disk = Path(saved["disk"])
    sealed_disk.seal_digest(disk)
    sealed_disk.check_disk(disk, runner_vm.DISK_MAX_GIB)
    runner_vm.operation(lab, saved["repository"])


def failed_inputs(detail: str, remediation: str) -> list[Result]:
    return [Result("runner", "inputs", False, detail, remediation)]


def recorded_repository(lab: "Sandbox") -> str:
    """The repository of the current Runner VM, or "" when there is no record."""
    if not runner_vm.exists(lab):
        return ""
    record = runner_vm.directory(lab) / "environment.json"
    if not record.is_file():
        return ""
    try:
        value = runner_vm.record(record.parent)
        if not isinstance(value, dict) or not isinstance(value.get("repository"), str):
            raise ValueError("it names no repository")
    except ValueError as error:
        raise ValueError(
            f"The Runner VM record {record} is invalid: {error}"
        ) from error
    return str(value["repository"])


def results(lab: "Sandbox", config: dict[str, Any]) -> list[Result]:
    """Can apply bring the Runner back? No rows when there is no Runner to lose."""
    name = lab.name.removeprefix("campo-")
    create = f"./campo sandbox runner create {name}"
    try:
        saved = load(lab)
    except ERRORS as error:
        # The file can't say which repository it was for, so any Runner or
        # opted-in repository counts.
        if not opted_in(config) and not runner_vm.exists(lab):
            return []
        return failed_inputs(str(error), f"Run {create} once with all its arguments.")
    if saved is None and not runner_vm.exists(lab):
        return []
    # apply reads the record to remove the VM, so it must be readable either way.
    try:
        alias = recorded_repository(lab)
    except ERRORS as error:
        return failed_inputs(str(error), f"Run {create} once with all its arguments.")
    if saved is None:
        if alias and alias not in opted_in(config):
            return []
        return failed_inputs(
            "No Runner inputs are remembered, so apply can't recreate the Runner.",
            f"Run {create} once with all its arguments.",
        )
    if saved["repository"] not in opted_in(config):
        return []
    try:
        verify(lab, saved)
    except ERRORS as error:
        return failed_inputs(
            str(error),
            f"Replace the file at the same path, or run {create} with new inputs.",
        )
    return [Result("runner", "inputs", True, "apply can recreate the Runner VM")]


def require(lab: "Sandbox", config: dict[str, Any]) -> None:
    """Refuse to remove a Runner VM that apply couldn't create again."""
    failed = [result for result in results(lab, config) if not result.ok]
    if failed:
        lines = "\n".join(str(result) for result in failed)
        raise RuntimeError(
            f"The Runner VM was not removed and the sandbox was not updated.\n{lines}\n"
            "To apply without a Runner, run runner destroy first."
        )


def retire(lab: "Sandbox", retiring: bool) -> None:
    """Retire the Runner while the sandbox can still unregister it."""
    if retiring:
        runner_vm.destroy(lab, runner_vm.directory(lab), withdraw=False)
        print("Runner VM retired for this release.")


def _stream_fd(stream: Any) -> int | None:
    """Return a stream's OS file descriptor, or None if it has none."""
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
        return None
    return fd if isinstance(fd, int) and fd >= 0 else None


def _fd_broken_num(fd: int) -> bool:
    """Return True when an OS file descriptor reports a broken pipe (POLLERR)."""
    try:
        poller = select.poll()
        poller.register(fd, 0)
        events = dict(poller.poll(0))
    except (OSError, ValueError):
        return False
    return bool(events.get(fd, 0) & select.POLLERR)


class StatusOutput(io.TextIOBase):
    """Pass status lines to a stream, and drop them once that stream fails.

    Apply can fail because its own output broke, for example when the reader of
    a pipe exits. Creating the Runner VM again must not depend on that output.
    """

    def __init__(self, stream: Any, on_broken: Any = None) -> None:
        super().__init__()
        self.stream = stream
        self.broken = False
        self.on_broken = on_broken

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        self.attempt(lambda: self.stream.write(text))
        return len(text)

    def flush(self) -> None:
        self.attempt(self.stream.flush)

    def attempt(self, action: Any) -> None:
        if self.broken:
            return
        try:
            action()
        # ValueError is a stream that is already closed.
        except (OSError, ValueError):
            self.broken = True
            if self.on_broken is not None:
                self.on_broken(self.stream)


class _PipeSilencer:
    """Redirect broken output descriptors to /dev/null and restore them on exit."""

    def __init__(self) -> None:
        self._saved: dict[int, int] = {}
        self._devnull: int | None = None

    def silence_fd(self, fd: int) -> None:
        if fd < 0 or fd in self._saved:
            return
        try:
            if self._devnull is None:
                self._devnull = os.open(os.devnull, os.O_WRONLY)
            copy = os.dup(fd)
            try:
                os.dup2(self._devnull, fd)
            except OSError:
                os.close(copy)
                raise
            self._saved[fd] = copy
        except OSError:
            pass

    def silence_stream(self, stream: Any) -> None:
        fd = _stream_fd(stream)
        if fd is not None:
            self.silence_fd(fd)

    def restore(self) -> None:
        for fd, copy in self._saved.items():
            try:
                os.dup2(copy, fd)
            finally:
                os.close(copy)
        if self._devnull is not None:
            os.close(self._devnull)


@contextmanager
def output_may_fail() -> Iterator[None]:
    """Keep going when printing fails and shield child processes from closed pipes.

    Child processes inherit OS file descriptors 1 and 2 rather than Python's
    `sys.stdout`/`sys.stderr`. A pipe with no reader reports `POLLERR` on Linux
    (or fails on the next Python write). Redirecting broken descriptors to
    `/dev/null` for the block prevents child processes from failing with
    `SIGPIPE`/`EPIPE`; the original descriptors are restored on exit.
    """
    silencer = _PipeSilencer()
    # Check OS fds 1 and 2 directly as well as Python stream descriptors so
    # capture wrappers (such as pytest's) cannot hide a broken OS pipe.
    fds = {1, 2} | {
        fd
        for stream in (sys.stdout, sys.stderr)
        if (fd := _stream_fd(stream)) is not None
    }
    for fd in sorted(fds):
        if _fd_broken_num(fd):
            silencer.silence_fd(fd)
    try:
        with (
            redirect_stdout(StatusOutput(sys.stdout, silencer.silence_stream)),
            redirect_stderr(StatusOutput(sys.stderr, silencer.silence_stream)),
        ):
            yield
    finally:
        silencer.restore()


def online(lab: "Sandbox") -> bool:
    target = runner_vm.directory(lab)
    return (target / "environment.json").is_file() and testenv.service_state(
        target, "ActiveState"
    ) == "active"


def bring_back(lab: "Sandbox", config: dict[str, Any]) -> None:
    """Create the Runner VM again unless it is running. Errors come out as raised."""
    name = lab.name.removeprefix("campo-")
    try:
        saved = load(lab)
    except ERRORS:
        if not opted_in(config):
            return
        raise
    if saved is None:
        if opted_in(config) and not runner_vm.exists(lab):
            print(f"No Runner VM. Run ./campo sandbox runner create {name} once.")
        return
    if saved["repository"] not in opted_in(config):
        return
    # If systemd can't say, stop here: creating would replace a VM that may be fine.
    if online(lab):
        return
    print(f"Creating the Runner VM for {saved['repository']} again.", flush=True)
    args = argparse.Namespace(
        **{field: saved[field] for field in FIELDS}
        | {field: Path(saved[field]) for field in FILES}
        | {"check_image_id": check_image(saved)}
    )
    runner_vm.create(lab, args)
    remember_or_warn(lab, args)


def restore(lab: "Sandbox", config: dict[str, Any]) -> None:
    """After apply, create the Runner VM again unless it is already running."""
    try:
        with output_may_fail():
            bring_back(lab, config)
    except ERRORS as error:
        raise RuntimeError(
            f"The sandbox is updated, but the Runner VM did not come back: {error}\n"
            f"Fix that, then run {create_command(lab)}."
        ) from error


@contextmanager
def recreate_on_failure(lab: "Sandbox", retiring: bool) -> Iterator[None]:
    """When apply fails after it removed the Runner VM, create the VM again.

    Nothing can merge without the Runner, so apply brings it back as soon as the
    sandbox is whole again: before the update was journalled, after a rollback,
    or after the new release was published. An unfinished update stays manual:
    the sandbox may be half updated or kept for inspection, and `recover` may
    roll it back under a new Runner.
    """
    try:
        yield
    except ERRORS as error:
        # A failed destroy can leave the VM in place.
        if not retiring or runner_vm.exists(lab):
            raise
        gone = "The Runner VM was removed and has not been created again."
        name = lab.name.removeprefix("campo-")
        if lab.pending.exists():
            raise RuntimeError(
                f"{error}\n{gone}\n"
                f"Run ./campo sandbox recover {name}, then {create_command(lab)}"
            ) from error
        try:
            with output_may_fail():
                print("Apply failed after it removed the Runner VM.", flush=True)
                bring_back(lab, lab.read())
        except ERRORS as runner_error:
            raise RuntimeError(
                f"{error}\n{gone} Creating it failed: {runner_error}\n"
                f"Fix that, then run {create_command(lab)}"
            ) from error
        if not runner_vm.exists(lab):
            raise RuntimeError(f"{error}\n{gone}\nRun {create_command(lab)}") from error
        raise RuntimeError(f"{error}\nThe Runner VM is running again.") from error


def dispatch(lab: "Sandbox", args: argparse.Namespace) -> None:
    """Run a `sandbox runner` command and keep the remembered inputs in step."""
    # Presence is enough: destroy must also clear a file that can't be read.
    if args.runner_action == "destroy" and (
        lab.state.is_file() and lab.read().get("instance_id") and path(lab).is_file()
    ):
        if not runner_vm.directory(lab).is_dir():
            print("Forgot the Runner inputs; apply won't create a Runner VM.")
            forget(lab)
            return
        try:
            runner_vm.dispatch(lab, args)
        except BaseException:
            # Once the VM is gone, apply must not bring it back, even if deleting
            # its registrations failed. While it remains, apply may replace it.
            if not runner_vm.exists(lab):
                forget(lab)
            raise
        forget(lab)
        return
    runner_vm.dispatch(lab, args)
    if args.runner_action == "create":
        remember_or_warn(lab, args)
