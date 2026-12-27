"""Shared fixtures for the Campo test suite."""

import functools
import ipaddress
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from control_plane.sandbox import cache, hold, install, preflight

#: The real apply preflight, for tests that request the `real_preflight` fixture.
REAL_PREFLIGHT = preflight.require


@pytest.fixture
def real_preflight():
    """Keep the host preflight in `lifecycle.apply` for this test."""
    return REAL_PREFLIGHT


@pytest.fixture(autouse=True)
def _skip_host_preflight(request, monkeypatch):
    # Apply tests run on CI hosts without KVM, Lima or QEMU and drive a fake
    # VM, so the host checks are replaced unless a test asks for them.
    if "real_preflight" not in request.fixturenames:
        monkeypatch.setattr(preflight, "require", lambda *_args, **_kwargs: None)


@pytest.fixture
def real_hold():
    """Keep the hold on new runs in `lifecycle.apply` for this test."""


@pytest.fixture(autouse=True)
def _skip_hold(request, monkeypatch):
    # Apply tests drive a fake VM with no Paperclip server to hold runs in.
    if "real_hold" not in request.fixturenames:
        monkeypatch.setattr(hold, "begin", lambda _lab: False)


@pytest.fixture
def tier_helpers() -> Any:
    """This module, so the tier tests can exercise the helpers directly."""
    return sys.modules[__name__]


@pytest.fixture
def guest(tmp_path, monkeypatch):
    root = tmp_path / "source"
    root.mkdir()
    monkeypatch.setattr(install, "ROOT", root)
    monkeypatch.setattr(install, "HOME", tmp_path)
    monkeypatch.setattr(install, "PRIVATE", tmp_path / "private")
    monkeypatch.setattr(install, "STATE", tmp_path / "stack")
    monkeypatch.setattr(cache, "PREPARED", tmp_path / "prepared")
    monkeypatch.setattr(cache, "input_digest", lambda _source: "current")
    monkeypatch.setattr(install, "require_guest", lambda: None)
    monkeypatch.setenv("CAMPO_REQUIRE_PREPARED", "1")
    monkeypatch.setenv("CAMPO_INSTANCE_ID", "new-instance")
    cache.PREPARED.mkdir()
    return tmp_path


REPO_ROOT = Path(__file__).resolve().parent.parent

#: Markers that gate a test on a host capability. Keep in sync with the
#: ``[tool.pytest.ini_options].markers`` list in ``pyproject.toml``.
CAPABILITY_MARKERS = (
    "requires_docker",
    "requires_kvm",
    "requires_network",
    "requires_node",
)

#: ``CAMPO_REQUIRE=docker,node`` (or ``all``) turns a missing capability into a
#: failure instead of a skip, so a host that should have it cannot quietly
#: shrink the suite.
REQUIRE_ENV = "CAMPO_REQUIRE"

#: ``host:port`` used to probe outbound network access.
NETWORK_PROBE = os.environ.get("CAMPO_NETWORK_PROBE", "1.1.1.1:443")

#: Checkout paths that stay out of the hermetic copy of the repository.
COPIED_IGNORES = (
    ".git",
    ".venv",
    "node_modules",
    "artifacts",
    ".mise",
    ".ansible",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".import_linter_cache",
)


class Capability(NamedTuple):
    """Whether a host capability is usable, plus the probe result."""

    available: bool
    detail: str


class CapabilityBlock(NamedTuple):
    """An unmet capability marker; ``fail`` is set when CAMPO_REQUIRE demands it."""

    fail: bool
    reason: str


def _run(argv: list[str], timeout: float = 10.0) -> tuple[int, str]:
    try:
        done = subprocess.run(  # noqa: S603 -- fixed interpreter probes, never model input
            argv, capture_output=True, text=True, timeout=timeout, check=False
        )
    except (
        OSError,
        subprocess.SubprocessError,
    ) as error:  # pragma: no cover - host dependent
        return 127, str(error)
    return done.returncode, (done.stdout or done.stderr or "").strip()


def _last_line(text: str) -> str:
    lines = text.splitlines()
    return lines[-1] if lines else "no output"


def _probe_docker() -> Capability:
    binary = shutil.which("docker")
    if binary is None:
        return Capability(False, "docker: not on PATH")
    code, out = _run([binary, "version", "--format", "{{.Server.Version}}"])
    if code != 0:
        return Capability(False, f"docker: no reachable daemon ({_last_line(out)})")
    return Capability(True, f"docker: server {out}")


def _probe_kvm() -> Capability:
    node = Path("/dev/kvm")
    if not node.exists():
        return Capability(False, "kvm: /dev/kvm is missing")
    if not os.access(node, os.R_OK | os.W_OK):
        return Capability(False, "kvm: /dev/kvm is not readable and writable")
    return Capability(True, "kvm: /dev/kvm is present")


def _probe_network() -> Capability:
    host, _, port = NETWORK_PROBE.rpartition(":")
    if not host or not port.isdigit():
        return Capability(
            False, f"network: CAMPO_NETWORK_PROBE={NETWORK_PROBE!r} is not host:port"
        )
    try:
        with socket.create_connection((host, int(port)), timeout=3.0):
            return Capability(True, f"network: connected to {NETWORK_PROBE}")
    except OSError as error:
        return Capability(False, f"network: cannot reach {NETWORK_PROBE} ({error})")


def _probe_node() -> Capability:
    binary = shutil.which("node")
    if binary is None:
        return Capability(False, "node: not on PATH")
    code, out = _run([binary, "--version"])
    if code != 0:
        return Capability(False, f"node: {binary} --version failed")
    return Capability(True, f"node: {out}")


PROBES = {
    "requires_docker": _probe_docker,
    "requires_kvm": _probe_kvm,
    "requires_network": _probe_network,
    "requires_node": _probe_node,
}


@functools.cache
def _capability(marker: str) -> Capability:
    return PROBES[marker]()


def capabilities() -> dict[str, Capability]:
    """Probe every capability once per session."""
    return {marker: _capability(marker) for marker in CAPABILITY_MARKERS}


def required_capabilities() -> frozenset[str]:
    """Capabilities the caller insists on: ``CAMPO_REQUIRE=docker,node``."""
    return frozenset(
        part.strip()
        for part in os.environ.get(REQUIRE_ENV, "").split(",")
        if part.strip()
    )


def capability_block(
    marker: str,
    probed: Mapping[str, Capability],
    required: frozenset[str],
) -> CapabilityBlock | None:
    """Return why a capability marker blocks this test, or None when it holds."""
    capability = probed[marker]
    if capability.available:
        return None
    name = marker.removeprefix("requires_")
    reason = f"{marker}: {capability.detail}"
    return CapabilityBlock(fail=name in required or "all" in required, reason=reason)


def pytest_runtest_setup(item: pytest.Item) -> None:
    """Skip a capability test on a host that lacks it, or fail when required."""
    required = required_capabilities()
    for marker in CAPABILITY_MARKERS:
        if item.get_closest_marker(marker) is None:
            continue
        # Unmarked tests must not probe the network or other host services.
        block = capability_block(marker, {marker: _capability(marker)}, required)
        if block is None:
            continue
        if block.fail:
            pytest.fail(f"{block.reason} ({REQUIRE_ENV} requires it)")
        pytest.skip(block.reason)


def _is_loopback(host: str) -> bool:
    if host in {"", "localhost"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make outbound TCP fail, leaving loopback and unix sockets alone."""
    real_connect = socket.socket.connect

    def guarded_connect(self: socket.socket, address: Any) -> None:
        if self.family != socket.AF_UNIX and isinstance(address, tuple):
            if not _is_loopback(str(address[0])):
                raise OSError(_blocked(address))
        real_connect(self, address)

    real_create_connection = socket.create_connection

    def guarded_create_connection(
        address: tuple[str, int], *args: Any, **kwargs: Any
    ) -> Any:
        if not _is_loopback(str(address[0])):
            raise OSError(_blocked(address))
        return real_create_connection(address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)


def _blocked(address: object) -> str:
    return f"network access is blocked by the hermetic_repo fixture: {address!r}"


@pytest.fixture
def hermetic_repo(tmp_path, monkeypatch):
    """A writable copy of the checkout with HOME, git and the network pinned away.

    Tests must not mutate the shared checkout: they run against this copy, with
    git config, XDG state and the network isolated from the host.
    """
    home = tmp_path / "home"
    scratch = tmp_path / "tmp"
    for directory in (home, scratch):
        directory.mkdir()
    repo = tmp_path / "repo"
    shutil.copytree(
        REPO_ROOT,
        repo,
        ignore=shutil.ignore_patterns(*COPIED_IGNORES),
        symlinks=True,
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / "xdg-cache"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg-config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / "xdg-data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "xdg-state"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(home / "xdg-runtime"))
    monkeypatch.delenv("GIT_DIR", raising=False)
    block_network(monkeypatch)
    return repo


def checkout_status() -> str | None:
    """``git status --porcelain`` of the checkout, or None without a checkout."""
    if not (REPO_ROOT / ".git").exists() or shutil.which("git") is None:
        return None
    code, out = _run(["git", "-C", str(REPO_ROOT), "status", "--porcelain"])
    return out if code == 0 else None


@pytest.fixture(scope="session", autouse=True)
def _checkout_is_not_test_scratch():
    """Fail when a test writes into the checkout instead of a temp directory."""
    before = checkout_status()
    yield
    after = checkout_status()
    if before is None or after is None or before == after:
        return
    added = sorted(set(after.splitlines()) - set(before.splitlines()))
    pytest.fail(
        "tests modified the checkout instead of a temporary directory: "
        + "; ".join(added)
    )


# The offline check image ships a different userland than a worker, so a test that
# executes an authored script must never find its tools by reading the ambient
# PATH, HOME or rootfs (CAM-68). `hermetic` gives such a test a closed environment.
SYSTEM_TOOLS = "/usr/bin:/bin"


@dataclass
class Hermetic:
    """A closed PATH, HOME and scratch area for tests that execute a script.

    The test provides every tool the script may use through `tool()`. Only that
    stub directory is on PATH ahead of the host's core utilities, and HOME, the
    XDG roots and the working directory all live under the test's own `tmp_path`,
    and TMPDIR is a folder made for this test, so the verdict cannot depend on the ambient environment of the
    host (or container) that runs the suite.
    """

    root: Path
    scratch: Path

    def __post_init__(self) -> None:
        self.bin.mkdir()
        for name in ("home", "config", "state", "cache", "data"):
            (self.root / name).mkdir(exist_ok=True)

    @property
    def bin(self) -> Path:
        """The only directory ahead of the host's core utilities on PATH."""
        return self.root / "bin"

    @property
    def calls(self) -> Path:
        """The file every stub appends its argv to."""
        return self.root / "calls.log"

    def tool(self, name: str, body: str) -> Path:
        """Write an executable `/bin/sh` stub that records each call it serves."""
        path = self.bin / name
        path.write_text(
            "#!/bin/sh\n"
            "[ -n \"${HERMETIC_CALLS:-}\" ] && printf '%s\\n' "
            f'"{name} $*" >> "$HERMETIC_CALLS"\n'
            f"{body}\n"
        )
        path.chmod(0o755)
        return path

    def invoked(self, name: str) -> list[str]:
        """The argv of every call `name` served, in order."""
        if not self.calls.exists():
            return []
        return [
            line.split(" ", 1)[1] if " " in line else ""
            for line in self.calls.read_text().splitlines()
            if line.split(" ", 1)[0] == name
        ]

    def env(self, **extra: str) -> dict[str, str]:
        """The environment to hand a child process, plus test-specific extras."""
        return {
            "PATH": f"{self.bin}:{SYSTEM_TOOLS}",
            "HOME": str(self.root / "home"),
            "TMPDIR": str(self.scratch),
            # Ansible resolves ~/.ansible/tmp via /etc/passwd, which points to
            # /nonexistent for UID 65534 in the offline check container.
            "ANSIBLE_LOCAL_TEMP": str(self.scratch / "ansible-local"),
            "ANSIBLE_REMOTE_TEMP": str(self.scratch / "ansible-remote"),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_STATE_HOME": str(self.root / "state"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "XDG_DATA_HOME": str(self.root / "data"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HERMETIC_CALLS": str(self.calls),
            **extra,
        }

    def run(
        self,
        argv: Sequence[str],
        *,
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
        timeout: float | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Run `argv` with the closed environment and captured output."""
        return subprocess.run(  # noqa: S603 -- fixed fixture argument vectors
            argv,
            env=self.env(**(env or {})),
            cwd=cwd or self.root,
            capture_output=True,
            text=True,
            check=check,
            timeout=timeout,
        )

    def apply(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Point this process at the same closed environment for an in-process test."""
        for name, value in self.env().items():
            monkeypatch.setenv(name, value)


@pytest.fixture
def hermetic(tmp_path: Path) -> Iterator[Hermetic]:
    """A hermetic process environment for tests that execute an authored script."""
    # Ansible opens a Unix socket below TMPDIR, and macOS allows only 104 bytes for
    # the whole socket path. `tmp_path` contains the test's name and can be too long.
    with tempfile.TemporaryDirectory(prefix="campo-") as scratch:
        yield Hermetic(tmp_path, Path(scratch))
