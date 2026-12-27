"""Internal TLS replaces key and certificate files that don't belong together."""

from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from control_plane.host import config, internal_tls
from tests.test_host_internal_tls import _container_host, _write_yaml


@pytest.mark.parametrize("stem", ["ca", "server"])
def test_internal_tls_replaces_mismatched_key_and_cert(
    tmp_path: Path, stem: str
) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _container_host(tmp_path)))
    tdir = internal_tls.internal_tls_dir(cfg.state_dir)
    sans = internal_tls.tls_dns_names(cfg)
    internal_tls.ensure_internal_tls_certs(tdir, host_name=cfg.name, dns_names=sans)

    # A valid key from another pair, as left by a restore or interrupted write.
    other = ec.generate_private_key(ec.SECP256R1())
    (tdir / f"{stem}.key").write_bytes(
        other.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    broken = internal_tls.doctor_internal_tls(cfg)[0]
    assert broken.ok is False
    assert f"{stem}.key and {stem}.crt" in broken.detail

    internal_tls.ensure_internal_tls_certs(tdir, host_name=cfg.name, dns_names=sans)
    for name in ("ca", "server"):
        key = serialization.load_pem_private_key(
            (tdir / f"{name}.key").read_bytes(), password=None
        )
        cert = x509.load_pem_x509_certificate((tdir / f"{name}.crt").read_bytes())
        assert key.public_key() == cert.public_key()
    assert internal_tls.doctor_internal_tls(cfg)[0].ok is True


@pytest.mark.parametrize("keep", [0, 40], ids=["empty", "truncated"])
@pytest.mark.parametrize("name", ["ca.key", "ca.crt"])
def test_internal_tls_replaces_unreadable_ca(
    tmp_path: Path, name: str, keep: int
) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _container_host(tmp_path)))
    tdir = internal_tls.internal_tls_dir(cfg.state_dir)
    sans = internal_tls.tls_dns_names(cfg)
    internal_tls.ensure_internal_tls_certs(tdir, host_name=cfg.name, dns_names=sans)
    old_ca = (tdir / "ca.crt").read_bytes()
    old_leaf = (tdir / "server.crt").read_bytes()

    damaged = tdir / name
    damaged.write_bytes(damaged.read_bytes()[:keep])
    broken = internal_tls.doctor_internal_tls(cfg)[0]
    assert broken.ok is False
    assert "ca.key and ca.crt" in broken.detail

    internal_tls.ensure_internal_tls_certs(tdir, host_name=cfg.name, dns_names=sans)
    assert (tdir / "ca.crt").read_bytes() != old_ca
    assert (tdir / "server.crt").read_bytes() != old_leaf
    assert internal_tls.doctor_internal_tls(cfg)[0].ok is True
