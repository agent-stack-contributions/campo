"""Verify the project check workflow's `CAMPO_PACKAGES_CA` TLS handling.

Runs the exact certificate block from `examples/project/.forgejo/workflows/check.yml`
against a local loopback HTTPS server whose leaf certificate carries an IP SAN
(`127.0.0.1`), matching the sandbox package proxy. Covers both `npm` and `pip`.
"""

import base64
import hashlib
import http.server
import io
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from tests.test_project_check_npm import tarball

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / "examples/project/.forgejo/workflows/check.yml"
CERT_FILE = Path("/tmp/campo-packages.pem")  # noqa: S108 -- fixed workflow path
needs_npm = pytest.mark.skipif(shutil.which("npm") is None, reason="npm is missing")


def ca_setup_block() -> str:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    script = cast("str", workflow["jobs"]["source"]["steps"][0]["run"])
    match = re.search(
        r'(if \[ -n "\$\{CAMPO_PACKAGES_CA:-\}" \]; then\n.*?^fi)',
        script,
        re.S | re.M,
    )
    assert match, "the source job is missing its CAMPO_PACKAGES_CA setup block"
    return match.group(1)


def make_ip_san_ca(directory: Path) -> tuple[Path, Path, Path]:
    def openssl(*args: str) -> None:
        subprocess.run(  # noqa: S603 -- disposable synthetic certificates
            ["openssl", *args],  # noqa: S607
            cwd=directory,
            check=True,
            capture_output=True,
            timeout=10,
        )

    openssl(
        "genpkey",
        "-algorithm",
        "EC",
        "-pkeyopt",
        "ec_paramgen_curve:prime256v1",
        "-out",
        "ca.key",
    )
    openssl(
        "req",
        "-new",
        "-x509",
        "-key",
        "ca.key",
        "-days",
        "1",
        "-subj",
        "/CN=Campo Test CA",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
        "-addext",
        "keyUsage=critical,keyCertSign,cRLSign",
        "-out",
        "ca.pem",
    )
    openssl(
        "genpkey",
        "-algorithm",
        "EC",
        "-pkeyopt",
        "ec_paramgen_curve:prime256v1",
        "-out",
        "srv.key",
    )
    openssl(
        "req", "-new", "-key", "srv.key", "-subj", "/CN=127.0.0.1", "-out", "srv.csr"
    )
    (directory / "srv.ext").write_text(
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectAltName=IP:127.0.0.1\n"
    )
    openssl(
        "x509",
        "-req",
        "-in",
        "srv.csr",
        "-CA",
        "ca.pem",
        "-CAkey",
        "ca.key",
        "-CAcreateserial",
        "-days",
        "1",
        "-extfile",
        "srv.ext",
        "-out",
        "srv.pem",
    )
    return directory / "ca.pem", directory / "srv.pem", directory / "srv.key"


def build_wheel() -> tuple[str, bytes, str]:
    filename = "demo-1.0.0-py3-none-any.whl"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("demo.py", "VALUE = 1\n")
        archive.writestr(
            "demo-1.0.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: demo\nVersion: 1.0.0\n",
        )
        archive.writestr(
            "demo-1.0.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr("demo-1.0.0.dist-info/RECORD", "")
    data = buffer.getvalue()
    return filename, data, hashlib.sha256(data).hexdigest()


@pytest.fixture
def tls_registry(tmp_path: Path) -> Iterator[tuple[int, str, str, str]]:
    ca_path, srv_cert, srv_key = make_ip_san_ca(tmp_path)
    tgz = tarball(
        {"package/package.json": json.dumps({"name": "demo", "version": "1.0.0"})}
    )
    integrity = "sha512-" + base64.b64encode(hashlib.sha512(tgz).digest()).decode()
    wheel_name, wheel_bytes, wheel_sha256 = build_wheel()
    port_box: list[int] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            del format, args

        def do_GET(self) -> None:
            port = port_box[0]
            if self.path == "/demo":
                body = json.dumps(
                    {
                        "name": "demo",
                        "dist-tags": {"latest": "1.0.0"},
                        "versions": {
                            "1.0.0": {
                                "name": "demo",
                                "version": "1.0.0",
                                "dist": {
                                    "tarball": f"https://127.0.0.1:{port}/demo/-/demo-1.0.0.tgz",
                                    "integrity": integrity,
                                },
                            }
                        },
                    }
                ).encode()
                ctype = "application/json"
            elif self.path == "/demo/-/demo-1.0.0.tgz":
                body, ctype = tgz, "application/gzip"
            elif self.path == "/simple/demo/":
                body = (
                    f'<html><body><a href="/packages/{wheel_name}#sha256={wheel_sha256}">'
                    f"{wheel_name}</a></body></html>"
                ).encode()
                ctype = "text/html"
            elif self.path == f"/packages/{wheel_name}":
                body, ctype = wheel_bytes, "application/octet-stream"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile=str(srv_cert), keyfile=str(srv_key))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port_box.append(server.server_address[1])
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port_box[0], ca_path.read_text(), wheel_name, wheel_sha256
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        CERT_FILE.unlink(missing_ok=True)


def run_with_ca_block(
    command: str, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    script = f"set -euo pipefail\n{ca_setup_block()}\n{command}\n"
    clean = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": env["HOME"],
    } | env
    try:
        return subprocess.run(  # noqa: S603 -- runs extracted workflow CA block locally
            ["bash", "-c", script],  # noqa: S607
            env=clean,
            text=True,
            capture_output=True,
            check=False,
            timeout=30,
        )
    finally:
        CERT_FILE.unlink(missing_ok=True)


@needs_npm
def test_source_ca_block_enables_npm_against_ip_san_https(
    tmp_path: Path, tls_registry: Any
) -> None:
    port, ca_pem, _wheel_name, _wheel_sha256 = tls_registry
    base_env = {
        "HOME": str(tmp_path / "home"),
        "npm_config_registry": f"https://127.0.0.1:{port}",
    }
    Path(base_env["HOME"]).mkdir()
    cmd = (
        f"npm cache add --ignore-scripts --fetch-retries=0 "
        f'--cache "{tmp_path / "cache-no-ca"}" demo@1.0.0'
    )
    without_ca = run_with_ca_block(cmd, base_env)
    assert without_ca.returncode != 0
    cmd_ok = (
        f"npm cache add --ignore-scripts --fetch-retries=0 "
        f'--cache "{tmp_path / "cache-ca"}" demo@1.0.0'
    )
    with_ca = run_with_ca_block(cmd_ok, base_env | {"CAMPO_PACKAGES_CA": ca_pem})
    assert with_ca.returncode == 0, with_ca.stderr + with_ca.stdout


def test_source_ca_block_enables_pip_against_ip_san_https(
    tmp_path: Path, tls_registry: Any
) -> None:
    port, ca_pem, wheel_name, wheel_sha256 = tls_registry
    lock = tmp_path / "requirements.lock"
    lock.write_text(f"demo==1.0.0 --hash=sha256:{wheel_sha256}\n")
    home = tmp_path / "home"
    home.mkdir()
    wheels_bad = tmp_path / "wheels-bad"
    wheels_ok = tmp_path / "wheels-ok"
    wheels_bad.mkdir()
    wheels_ok.mkdir()
    base_env = {
        "HOME": str(home),
        "PIP_INDEX_URL": f"https://127.0.0.1:{port}/simple",
    }
    cmd_bad = (
        f'"{sys.executable}" -m pip download --only-binary=:all: --require-hashes '
        f'--no-deps --no-cache-dir --retries 0 -r "{lock}" -d "{wheels_bad}"'
    )
    without_ca = run_with_ca_block(cmd_bad, base_env)
    assert without_ca.returncode != 0
    cmd_ok = (
        f'"{sys.executable}" -m pip download --only-binary=:all: --require-hashes '
        f'--no-deps --no-cache-dir --retries 0 -r "{lock}" -d "{wheels_ok}"'
    )
    with_ca = run_with_ca_block(cmd_ok, base_env | {"CAMPO_PACKAGES_CA": ca_pem})
    assert with_ca.returncode == 0, with_ca.stderr + with_ca.stdout
    assert (wheels_ok / wheel_name).is_file()
