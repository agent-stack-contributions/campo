"""Verify the package listener's certificate chain with native OpenSSL."""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERIFY = ROOT / "components/packages/repository/verify-tls.sh"


def openssl(directory: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603 -- fixed commands with disposable test certificates
        ["openssl", *args],  # noqa: S607 -- native crypto CLI
        cwd=directory,
        check=True,
        capture_output=True,
        timeout=10,
    )


def root_certificate(directory: Path, filename: str, usage: str) -> None:
    openssl(
        directory,
        "req",
        "-new",
        "-x509",
        "-key",
        "root.key",
        "-days",
        "1",
        "-subj",
        "/CN=Fixture root",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
        "-addext",
        f"keyUsage=critical,{usage}",
        "-out",
        filename,
    )


def sign(directory: Path, name: str, issuer: str, extensions: str) -> None:
    openssl(
        directory,
        "genpkey",
        "-algorithm",
        "EC",
        "-pkeyopt",
        "ec_paramgen_curve:prime256v1",
        "-out",
        f"{name}.key",
    )
    openssl(
        directory,
        "req",
        "-new",
        "-key",
        f"{name}.key",
        "-subj",
        f"/CN=Fixture {name}",
        "-out",
        f"{name}.csr",
    )
    (directory / f"{name}.ext").write_text(extensions + "\n")
    openssl(
        directory,
        "x509",
        "-req",
        "-in",
        f"{name}.csr",
        "-CA",
        f"{issuer}.pem",
        "-CAkey",
        f"{issuer}.key",
        "-CAcreateserial",
        "-days",
        "1",
        "-extfile",
        f"{name}.ext",
        "-out",
        f"{name}.pem",
    )


def verify(
    directory: Path, certificate: str, ca: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- exact recipe helper with synthetic PEM files
        ["sh", str(VERIFY), certificate, ca],  # noqa: S607 -- native shell
        cwd=directory,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )


def test_tls_chain_uses_the_intermediate_and_refuses_a_bad_ca(tmp_path):
    openssl(
        tmp_path,
        "genpkey",
        "-algorithm",
        "EC",
        "-pkeyopt",
        "ec_paramgen_curve:prime256v1",
        "-out",
        "root.key",
    )
    root_certificate(tmp_path, "root.pem", "keyCertSign,cRLSign")
    root_certificate(tmp_path, "bad-root.pem", "digitalSignature")
    sign(
        tmp_path,
        "intermediate",
        "root",
        "basicConstraints=critical,CA:TRUE,pathlen:0\n"
        "keyUsage=critical,keyCertSign,cRLSign\n"
        "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid",
    )
    leaf_extensions = (
        "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
        "extendedKeyUsage=serverAuth\nsubjectAltName=IP:192.168.5.2\n"
        "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid"
    )
    sign(tmp_path, "direct", "root", leaf_extensions)
    sign(tmp_path, "leaf", "intermediate", leaf_extensions)
    (tmp_path / "chain.pem").write_bytes(
        (tmp_path / "leaf.pem").read_bytes()
        + (tmp_path / "intermediate.pem").read_bytes()
    )
    direct = verify(tmp_path, "direct.pem", "root.pem")
    assert direct.returncode == 0, direct.stderr
    chain = verify(tmp_path, "chain.pem", "root.pem")
    assert chain.returncode == 0, chain.stderr
    missing = verify(tmp_path, "leaf.pem", "root.pem")
    assert missing.returncode != 0
    assert "unable to get local issuer certificate" in missing.stderr
    bad_ca = verify(tmp_path, "chain.pem", "bad-root.pem")
    assert bad_ca.returncode != 0
    assert "key usage does not include certificate signing" in bad_ca.stderr
