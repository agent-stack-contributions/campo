"""Issue and check the private CA and server certificate for the internal TLS proxy."""

import ipaddress
import os
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

INTERNAL_TLS_PROXY_HOST = "hermes-tls-proxy"
# 10-year private CA lifetime avoids unexpected internal outages; 825-day leaf
# certificate lifetime matches standard TLS client caps (e.g. macOS/OpenSSL).
# A 30-day renewal window prevents expiry during long-running host operation
# without churning leaf certificates on every `campo host apply`.
_CA_VALIDITY_DAYS = 3650
_LEAF_VALIDITY_DAYS = 825
_LEAF_RENEWAL_WINDOW_DAYS = 30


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


def key_matches_cert(key_path: Path, cert_path: Path) -> bool:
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
        and key_matches_cert(ca_key_path, ca_cert_path)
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


def leaf_cert_valid(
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
        and leaf_cert_valid(server_cert_path, ca_cert, set(required))
        and key_matches_cert(server_key_path, server_cert_path)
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
