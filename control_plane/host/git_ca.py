"""Trust a private certificate authority for connected-host Git clients."""

import hashlib
import os
import socket
import ssl
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding

from control_plane.common.certificates import CERTIFICATES
from control_plane.common.constants import CheckResult
from control_plane.common.yaml_io import atomic_write_text

if TYPE_CHECKING:
    from control_plane.host.config import HermesProfile, HostConfig

CONTAINER_PATH = "/run/campo-git-ca.pem"
DIGEST_LABEL = "campo.git-ca-sha256"


def bundle_path(config: "HostConfig") -> Path:
    return config.state_dir / "git-ca.pem"


def certificates(path: Path) -> str:
    """Never copy arbitrary private file contents into a readable mount."""
    try:
        if not path.is_file():
            raise ValueError("not a file")
        with path.open("rb") as stream:
            # Accept only owner-writable 0600 or 0644 files; reject group/world-writable
            # files and read-only modes (0400/0444) so certificate rotation stays safe.
            if stat.S_IMODE(os.fstat(stream.fileno()).st_mode) not in (0o600, 0o644):
                raise ValueError("expected mode 0600 or 0644")
            raw = stream.read()
        if not CERTIFICATES.fullmatch(raw.decode("ascii")):
            raise ValueError("expected only certificates")
        certs = x509.load_pem_x509_certificates(raw)
        return b"".join(c.public_bytes(Encoding.PEM) for c in certs).decode("ascii")
    except (OSError, ValueError) as exc:
        raise ValueError(
            "git_provider.ca_file needs a 0600 or 0644 file with PEM certificates only"
        ) from exc


def validate_ca(path: Path | None, url: str) -> Path | None:
    if path is not None:
        if urlsplit(url).scheme != "https" or not urlsplit(url).hostname:
            raise ValueError("git_provider.ca_file requires an HTTPS Git host")
        certificates(path)
    return path


def _bundle(source: Path) -> str:
    # Merge system roots so pointing clients at the private CA keeps public roots
    # trusted, and ignore an operator shell's SSL_CERT_FILE override.
    system = Path(ssl.get_default_verify_paths().openssl_cafile)
    if not system.is_file():
        # Debian/Ubuntu containers keep the combined roots at this path when
        # OpenSSL's compiled-in default file path is absent.
        system = Path("/etc/ssl/certs/ca-certificates.crt")
    if not ssl.create_default_context(cafile=str(system)).get_ca_certs():
        raise ValueError("No system trust roots found")
    return system.read_text(encoding="utf-8") + "\n" + certificates(source)


def render_bundle(config: "HostConfig") -> None:
    source = config.git_provider.ca_file
    path = bundle_path(config)
    if not source:
        # Remove stale bundles on unset so re-adding a different ca_file later
        # does not trip doctor's stale-bundle check before the next apply.
        path.unlink(missing_ok=True)
        return
    if path.resolve() == source.resolve():
        raise ValueError("git_provider.ca_file must be outside the generated bundle")
    text = _bundle(source)
    # Preserve the inode on unchanged applies: Docker binds the file, not its name.
    if (
        path.is_symlink()
        or not path.is_file()
        or path.read_text() != text
        or stat.S_IMODE(path.stat().st_mode) != 0o644
    ):
        atomic_write_text(path, text, mode=0o644)


def apply_container_ca(
    config: "HostConfig", profile: "HermesProfile", service: dict[str, Any]
) -> None:
    if not (profile.git_access and config.git_provider.ca_file):
        return
    bundle = bundle_path(config)
    service["volumes"].append(f"{bundle}:{CONTAINER_PATH}:ro")
    # Containers also set SSL_CERT_FILE and REQUESTS_CA_BUNDLE so Python and HTTP
    # clients inside the opted-in container trust the private CA (including for
    # model providers), whereas native host units set only GIT_SSL_CAINFO so
    # host-process TLS trust remains untouched.
    for key in ("GIT_SSL_CAINFO", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        service["environment"][key] = CONTAINER_PATH
    # Recreate on rotation so a running container cannot retain the old inode.
    service.setdefault("labels", {})[DIGEST_LABEL] = hashlib.sha256(
        bundle.read_bytes()
    ).hexdigest()


@contextmanager
def doctor_cafile(config: "HostConfig") -> Iterator[str | None]:
    source = config.git_provider.ca_file
    if not source:
        yield None
        return
    path = bundle_path(config)
    expected = _bundle(source)
    if path.exists() or path.is_symlink():
        if (
            path.is_symlink()
            or not path.is_file()
            or stat.S_IMODE(path.stat().st_mode) != 0o644
            or path.read_text() != expected
        ):
            raise ValueError("Git trust bundle changed. Run campo host apply.")
        yield str(path)
        return
    # Before the first apply, check the same roots without changing host state.
    with TemporaryDirectory() as directory:
        path = Path(directory) / "bundle.pem"
        path.write_text(expected)
        yield str(path)


def doctor_git_ca(config: "HostConfig") -> list[CheckResult]:
    gp = config.git_provider
    if not gp.ca_file:
        return []
    try:
        parsed = urlsplit(gp.url)
        host = parsed.hostname
        if not host:
            raise ValueError("git_provider.ca_file requires an HTTPS Git host")
        port = parsed.port or 443
        with doctor_cafile(config) as cafile:
            context = ssl.create_default_context(cafile=cafile)
            # Five seconds allows a TLS handshake without a long wait on a stalled
            # host. Verify the certificate chain and hostname directly so 401/403/
            # 404/405 HTTP responses or redirects on HEAD / do not fail a valid cert.
            with (
                socket.create_connection((host, port), timeout=5) as raw,
                context.wrap_socket(raw, server_hostname=host),
            ):
                pass
    except (OSError, ssl.SSLError, ValueError) as exc:
        return [CheckResult("git_provider", "HTTPS certificate", False, str(exc))]
    return [CheckResult("git_provider", "HTTPS certificate", True, "Verified Git host")]
