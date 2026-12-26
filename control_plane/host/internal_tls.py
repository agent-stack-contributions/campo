"""Provision a private CA and internal nginx TLS proxy for container-mode hosts.

Paperclip's `hermes_gateway` adapter rejects plain `http://` for non-loopback
container hostnames (`hermes_gateway_plain_http_remote_denied`), and setting
`dangerouslyAllowInsecureRemoteHttp` still fails harness verification.
Paperclip's Zulip client likewise requires HTTPS for non-loopback URLs.
Generating a per-deployment CA and running an internal `nginx` TLS terminator
with no published host ports lets Paperclip reach Hermes (and optional managed
Zulip) over strict TLS using `NODE_EXTRA_CA_CERTS`.
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import yaml
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from control_plane.common.constants import CheckResult

if TYPE_CHECKING:
    from control_plane.host.config import HostConfig

# Shared pinned nginx digest from components/packages/repository/compose.yml.
INTERNAL_TLS_PROXY_IMAGE = (
    "nginx@sha256:a8b39bd9cf0f83869a2162827a0caf6137ddf759d50a171451b335cecc87d236"
)
INTERNAL_TLS_PROXY_HOST = "hermes-tls-proxy"
INTERNAL_CA_MOUNT_PATH = "/etc/ssl/certs/campo-internal-ca.crt"
# Sizes cover nginx master + workers handling concurrent Hermes gateway calls
# (low memory footprint compared to Hermes itself) while bounding runaway spawns.
# Lowering below ~64m/64 PIDs risks OOM or worker fork failures under burst traffic;
# retest under concurrent heartbeats before tightening.
INTERNAL_TLS_MEM_LIMIT = "128m"
INTERNAL_TLS_PIDS_LIMIT = 128
# 25 MiB covers large Hermes prompt/tool payloads without unbounded buffering;
# 300s read/send timeouts accommodate long-running synchronous gateway turns.
# Lowering timeouts can abort valid turns with HTTP 504; test long turns before lowering.
INTERNAL_TLS_MAX_BODY_SIZE = "25m"
INTERNAL_TLS_PROXY_TIMEOUT = "300s"
TLS_CONFIG_DIGEST_LABEL = "org.campo.tls-config-sha256"
INTERNAL_CA_DIGEST_LABEL = "org.campo.internal-ca-sha256"

# 10-year private CA lifetime avoids unexpected internal outages; 825-day leaf
# certificate lifetime matches standard TLS client caps (e.g. macOS/OpenSSL).
# A 30-day renewal window prevents expiry during long-running host operation
# without churning leaf certificates on every `campo host apply`.
_CA_VALIDITY_DAYS = 3650
_LEAF_VALIDITY_DAYS = 825
_LEAF_RENEWAL_WINDOW_DAYS = 30


def internal_tls_dir(state_dir: Path) -> Path:
    """Return the directory holding per-deployment internal TLS files."""
    return state_dir / "tls"


def _write_private_key(path: Path, key: ec.EllipticCurvePrivateKey) -> None:
    raw = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
    finally:
        os.close(fd)
    os.chmod(path, 0o600)


def _write_cert(path: Path, cert: x509.Certificate) -> None:
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    os.chmod(path, 0o644)


def _key_matches_cert(key_path: Path, cert_path: Path) -> bool:
    """Return True if both files parse and hold the two halves of one key pair."""
    try:
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    except (ValueError, TypeError):
        return False
    return key.public_key() == cert.public_key()


def _load_or_create_ca(
    ca_key_path: Path, ca_cert_path: Path, host_name: str
) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate, bool]:
    # An unreadable or mismatched pair (interrupted write, restored file) cannot
    # sign leaves that clients trust, so fall through and issue a new CA.
    if (
        ca_key_path.is_file()
        and ca_cert_path.is_file()
        and _key_matches_cert(ca_key_path, ca_cert_path)
    ):
        key = serialization.load_pem_private_key(
            ca_key_path.read_bytes(), password=None
        )
        cert = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())
        if isinstance(key, ec.EllipticCurvePrivateKey):
            # Enforce owner-only mode on every reuse path, including leaf re-issuance.
            os.chmod(ca_key_path, 0o600)
            return key, cert, False
    ca_key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(UTC)
    subject = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, f"Campo Internal CA ({host_name})")]
    )
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=_CA_VALIDITY_DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_encipherment=False,
                content_commitment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    _write_private_key(ca_key_path, ca_key)
    _write_cert(ca_cert_path, ca_cert)
    return ca_key, ca_cert, True


def _leaf_cert_valid(
    server_cert_path: Path,
    ca_cert: x509.Certificate,
    required_sans: set[str],
) -> bool:
    """Return True if the leaf cert covers `required_sans`, trusts `ca_cert`, and is fresh."""
    if not server_cert_path.is_file():
        return False
    try:
        leaf = x509.load_pem_x509_certificate(server_cert_path.read_bytes())
        ext = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    except (ValueError, x509.ExtensionNotFound):
        return False
    names: set[str] = set(ext.value.get_values_for_type(x509.DNSName))
    names.update(str(ip) for ip in ext.value.get_values_for_type(x509.IPAddress))
    if not required_sans.issubset(names):
        return False
    now = datetime.now(UTC)
    if leaf.not_valid_before_utc > now or leaf.not_valid_after_utc <= now + timedelta(
        days=_LEAF_RENEWAL_WINDOW_DAYS
    ):
        return False
    ca_pub = ca_cert.public_key()
    if (
        not isinstance(ca_pub, ec.EllipticCurvePublicKey)
        or leaf.signature_hash_algorithm is None
    ):
        return False
    try:
        ca_pub.verify(
            leaf.signature,
            leaf.tbs_certificate_bytes,
            ec.ECDSA(leaf.signature_hash_algorithm),
        )
    except InvalidSignature:
        return False
    return True


def _san_entry(name: str) -> x509.GeneralName:
    try:
        return x509.IPAddress(ipaddress.ip_address(name))
    except ValueError:
        return x509.DNSName(name)


def ensure_internal_tls_certs(
    tls_dir: Path, *, host_name: str, dns_names: Sequence[str]
) -> dict[str, Path]:
    """Ensure a private CA and leaf cert covering `dns_names` exist in `tls_dir`.

    Reuses the existing CA and leaf cert when the CA was preserved, all requested
    SANs are present, the leaf verifies against the CA, it matches its private
    key, and it is outside the renewal window. Re-issues the leaf otherwise so
    Paperclip keeps valid TLS.
    """
    tls_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(tls_dir, 0o700)
    ca_key_path = tls_dir / "ca.key"
    ca_cert_path = tls_dir / "ca.crt"
    server_key_path = tls_dir / "server.key"
    server_cert_path = tls_dir / "server.crt"

    required = sorted({name.strip() for name in dns_names if name.strip()})
    ca_key, ca_cert, ca_created = _load_or_create_ca(
        ca_key_path, ca_cert_path, host_name
    )
    if (
        not ca_created
        and server_key_path.is_file()
        and _leaf_cert_valid(server_cert_path, ca_cert, set(required))
        and _key_matches_cert(server_key_path, server_cert_path)
    ):
        os.chmod(ca_key_path, 0o600)
        os.chmod(server_key_path, 0o600)
        return {
            "ca_key": ca_key_path,
            "ca_cert": ca_cert_path,
            "server_key": server_key_path,
            "server_cert": server_cert_path,
        }

    leaf_key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(UTC)
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(
            x509.Name(
                [x509.NameAttribute(NameOID.COMMON_NAME, INTERNAL_TLS_PROXY_HOST)]
            )
        )
        .issuer_name(ca_cert.subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=_LEAF_VALIDITY_DAYS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([_san_entry(name) for name in required]),
            critical=False,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    _write_private_key(server_key_path, leaf_key)
    _write_cert(server_cert_path, leaf_cert)
    return {
        "ca_key": ca_key_path,
        "ca_cert": ca_cert_path,
        "server_key": server_key_path,
        "server_cert": server_cert_path,
    }


def tls_dns_names(
    config: HostConfig, *, extra_dns_names: Sequence[str] = ()
) -> list[str]:
    """Return all DNS SANs needed for a host's internal TLS leaf certificate."""
    names = {INTERNAL_TLS_PROXY_HOST, "paperclip"}
    for profile in config.hermes.profiles:
        names.add(f"hermes-{profile.id}")
    names.update(n for n in extra_dns_names if n)
    return sorted(names)


def _server_block(listen_port: int, upstream: str, *, server_name: str = "_") -> str:
    return (
        "    server {\n"
        f"        listen {listen_port} ssl;\n"
        f"        server_name {server_name};\n"
        f"        client_max_body_size {INTERNAL_TLS_MAX_BODY_SIZE};\n"
        "        location / {\n"
        f"            set $upstream {upstream};\n"
        "            proxy_pass $upstream;\n"
        "            proxy_http_version 1.1;\n"
        "            proxy_set_header Host $http_host;\n"
        "            proxy_set_header X-Forwarded-Proto https;\n"
        "            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
        f"            proxy_read_timeout {INTERNAL_TLS_PROXY_TIMEOUT};\n"
        f"            proxy_send_timeout {INTERNAL_TLS_PROXY_TIMEOUT};\n"
        "        }\n"
        "    }\n"
    )


def render_tls_proxy_nginx_conf(
    config: HostConfig,
    *,
    extra_upstreams: Sequence[tuple[int, str, int]] = (),
    zulip_upstream: tuple[str, str] | None = None,
) -> str:
    """Render minimal nginx config terminating TLS with dynamic Docker DNS."""
    blocks = [
        _server_block(profile.port, f"http://hermes-{profile.id}:{profile.port}")
        for profile in config.hermes.profiles
    ]
    for listen_port, upstream_host, upstream_port in extra_upstreams:
        blocks.append(
            _server_block(listen_port, f"http://{upstream_host}:{upstream_port}")
        )
    if zulip_upstream is not None:
        hostname, target_url = zulip_upstream
        blocks.append(_server_block(443, target_url, server_name=hostname))
    return (
        "events {}\n\n"
        "http {\n"
        "    # Docker embedded DNS resolver lets nginx start before Hermes and pick up\n"
        "    # container IP changes after restarts when paired with variable proxy_pass.\n"
        "    resolver 127.0.0.11 valid=30s ipv6=off;\n"
        "    ssl_protocols TLSv1.2 TLSv1.3;\n"
        "    ssl_certificate /etc/nginx/tls/server.crt;\n"
        "    ssl_certificate_key /etc/nginx/tls/server.key;\n\n"
        + "\n".join(blocks)
        + "}\n"
    )


def ca_cert_digest(ca_cert_path: Path) -> str:
    """Return the SHA-256 hex digest of the internal CA certificate file."""
    return hashlib.sha256(ca_cert_path.read_bytes()).hexdigest()


def _tls_config_digest(tls_dir: Path) -> str:
    digest = hashlib.sha256()
    for name in ("nginx.conf", "server.crt", "server.key"):
        path = tls_dir / name
        digest.update(name.encode("utf-8"))
        if path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()


def tls_proxy_compose(
    config: HostConfig,
    tls_dir: Path,
    network_name: str,
    *,
    aliases: Sequence[str] = (),
    listen_ports: Sequence[int] = (),
) -> dict[str, Any]:
    """Render Docker Compose for the internal-only nginx TLS proxy (no host ports)."""
    net_aliases = [INTERNAL_TLS_PROXY_HOST, *(a for a in aliases if a)]
    active_ports = sorted(
        set(listen_ports) or {profile.port for profile in config.hermes.profiles}
    )
    port_list = " ".join(str(p) for p in active_ports)
    # The pinned Alpine nginx image ships /bin/sh and nc (no bash); probing each
    # configured TLS port on loopback confirms nginx loaded its certs and config
    # and is actively listening without requiring Hermes upstreams yet.
    # Double-escape `$p` as `$$p` so Compose does not interpolate it as empty.
    health_cmd = f"for p in {port_list}; do nc -z 127.0.0.1 $$p || exit 1; done"
    return {
        "services": {
            INTERNAL_TLS_PROXY_HOST: {
                "image": INTERNAL_TLS_PROXY_IMAGE,
                "networks": {"campo_host": {"aliases": net_aliases}},
                # Label forces Compose to recreate the proxy whenever nginx.conf or certs change.
                "labels": {TLS_CONFIG_DIGEST_LABEL: _tls_config_digest(tls_dir)},
                "volumes": [
                    f"{tls_dir / 'nginx.conf'}:/etc/nginx/nginx.conf:ro",
                    f"{tls_dir / 'server.crt'}:/etc/nginx/tls/server.crt:ro",
                    f"{tls_dir / 'server.key'}:/etc/nginx/tls/server.key:ro",
                ],
                "mem_limit": INTERNAL_TLS_MEM_LIMIT,
                "pids_limit": INTERNAL_TLS_PIDS_LIMIT,
                "security_opt": ["no-new-privileges:true"],
                "healthcheck": {
                    "test": ["CMD", "sh", "-c", health_cmd],
                    "interval": "37s",
                    "start_interval": "5s",
                    "timeout": "4s",
                    "retries": 3,
                    "start_period": "30s",
                },
                "restart": "unless-stopped",
            }
        },
        "networks": {
            "campo_host": {
                "name": network_name,
                "external": True,
            }
        },
    }


@dataclass(frozen=True)
class TlsProxyExtras:
    """Optional extra upstreams and SANs terminated by `hermes-tls-proxy`."""

    extra_upstreams: Sequence[tuple[int, str, int]] = ()
    extra_dns_names: Sequence[str] = ()
    aliases: Sequence[str] = ()
    zulip_upstream: tuple[str, str] | None = None


def build_tls_proxy_extras(
    config: HostConfig, extra_upstreams: Sequence[tuple[int, str, int]] = ()
) -> TlsProxyExtras:
    """Build TLS proxy extras, adding Zulip port-443 termination when configured."""
    z = config.zulip
    if z.enabled and z.ingress == "paperclip" and z.proxy_upstream:
        hostname = urlsplit(z.url).hostname
        if hostname:
            return TlsProxyExtras(
                extra_upstreams=extra_upstreams,
                extra_dns_names=(hostname,),
                aliases=(hostname,),
                zulip_upstream=(hostname, z.proxy_upstream),
            )
    return TlsProxyExtras(extra_upstreams=extra_upstreams)


def render_internal_tls(
    config: HostConfig,
    network_name: str,
    *,
    extras: TlsProxyExtras | None = None,
) -> tuple[Path | None, Path | None, dict[str, str]]:
    """Provision internal CA certs, nginx config, and proxy Compose when enabled."""
    if config.hermes.runtime != "container" or not config.hermes.internal_tls:
        return None, None, {}
    extra = extras or TlsProxyExtras()
    tdir = internal_tls_dir(config.state_dir)
    certs = ensure_internal_tls_certs(
        tdir,
        host_name=config.name,
        dns_names=tls_dns_names(config, extra_dns_names=extra.extra_dns_names),
    )
    (tdir / "nginx.conf").write_text(
        render_tls_proxy_nginx_conf(
            config,
            extra_upstreams=extra.extra_upstreams,
            zulip_upstream=extra.zulip_upstream,
        ),
        encoding="utf-8",
    )
    listen_ports = [p.port for p in config.hermes.profiles]
    listen_ports.extend(port for port, _host, _up_port in extra.extra_upstreams)
    if extra.zulip_upstream is not None:
        listen_ports.append(443)
    tls_compose_path = tdir / "compose.yaml"
    tls_compose_path.write_text(
        yaml.safe_dump(
            tls_proxy_compose(
                config,
                tdir,
                network_name,
                aliases=extra.aliases,
                listen_ports=listen_ports,
            ),
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    urls = {
        p.id: f"https://{INTERNAL_TLS_PROXY_HOST}:{p.port}"
        for p in config.hermes.profiles
    }
    return tls_compose_path, certs["ca_cert"], urls


def doctor_internal_tls(config: HostConfig) -> list[CheckResult]:
    """Verify internal CA/leaf certificates and 0600 keys on container hosts."""
    if config.hermes.runtime != "container" or not config.hermes.internal_tls:
        return []
    tdir = internal_tls_dir(config.state_dir)
    problems: list[str] = []
    for cert_name in ("ca.crt", "server.crt"):
        if not (tdir / cert_name).is_file():
            problems.append(f"missing {cert_name}")
    for key_name in ("ca.key", "server.key"):
        key_path = tdir / key_name
        if not key_path.is_file():
            problems.append(f"missing {key_name}")
        elif stat.S_IMODE(key_path.stat().st_mode) != 0o600:
            problems.append(f"{key_name} mode != 0600")
    for stem in ("ca", "server"):
        key_path, cert_path = tdir / f"{stem}.key", tdir / f"{stem}.crt"
        if (
            key_path.is_file()
            and cert_path.is_file()
            and not _key_matches_cert(key_path, cert_path)
        ):
            problems.append(f"{stem}.key and {stem}.crt unreadable or not a pair")
    tls_ok = not problems
    return [
        CheckResult(
            "tls",
            "internal TLS proxy certs",
            tls_ok,
            "CA, leaf cert, and matching 0600 keys present"
            if tls_ok
            else f"{', '.join(problems)} in {tdir}",
            "" if tls_ok else "Run `campo host apply` to provision internal TLS.",
        )
    ]
