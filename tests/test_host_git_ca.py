"""Private Git trust in rendered profiles and real HTTPS clients."""

import json
import os
import shutil
import ssl
import subprocess
import sys
import threading
from collections.abc import Iterator
from dataclasses import replace
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

import control_plane.git_provider as gp_mod
from control_plane.advisory import readers as advisory_readers
from control_plane.clients import paperclip as pc_mod
from control_plane.delivery import hold, reconcile
from control_plane.host import config, forgejo_auth, git_ca, render


def _run(directory: Path, *args: str) -> None:
    subprocess.run(args, cwd=directory, check=True, capture_output=True, timeout=10)  # noqa: S603 -- local test fixtures


def _root(directory: Path) -> Path:
    directory.mkdir(exist_ok=True)
    _run(
        directory,
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "ec",
        "-pkeyopt",
        "ec_paramgen_curve:prime256v1",
        "-nodes",
        "-subj",
        "/CN=Test root",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
        "-addext",
        "keyUsage=critical,keyCertSign,cRLSign",
        "-keyout",
        "ca.key",
        "-out",
        "ca.pem",
    )
    path = directory / "ca.pem"
    path.chmod(0o600)
    return path


def _site(
    directory: Path,
    ca: Path | None,
    url: str = "https://git.example.test",
    runtime: str = "container",
    multi: bool = False,
) -> config.HostConfig:
    settings: dict[str, Any] = {
        "name": "test-host",
        "state_dir": str(directory / "state"),
        "paperclip": {
            "port": 3100,
            "public_url": "https://board.example.test",
            "company_id": "co",
            "project_id": "one",
        },
        "git_provider": {"kind": "forgejo", "url": url, "repository": "team/code"},
        "hermes": {
            "runtime": runtime,
            "profiles": [
                {
                    "id": name,
                    "role": "engineer",
                    "name": name,
                    "port": 8642 + i,
                    "model": {"provider": "openai", "name": "test"},
                    "git_access": not i,
                }
                for i, name in enumerate(("dev", "other"))
            ],
        },
    }
    if ca:
        settings["git_provider"]["ca_file"] = str(ca.relative_to(directory))
    if multi:
        settings["delivery"] = {
            "targets": [
                {"project_id": name, "repository": "team/" + name}
                for name in ("one", "two")
            ]
        }
    path = directory / "host.yml"
    path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    return config.load(path)


def test_ca_source(tmp_path: Path) -> None:
    ca = _root(tmp_path)
    pem = ca.read_bytes()
    ca.chmod(0o640)
    with pytest.raises(ValueError, match="ca_file"):
        _site(tmp_path, ca)
    ca.chmod(0o644)
    with pytest.raises(ValueError, match="HTTPS"):
        _site(tmp_path, ca, "http://localhost")
    for suffix in [
        b"text",
        (tmp_path / "ca.key").read_bytes(),
        b"-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----",
    ]:
        ca.write_bytes(pem + suffix)
        with pytest.raises(ValueError, match="ca_file"):
            _site(tmp_path, ca)


def test_rotation_and_removal(tmp_path: Path) -> None:
    def services(site: config.HostConfig) -> dict[str, Any]:
        result = render.render_all(site, systemd_dir=tmp_path / "units")
        return cast(
            "dict[str, Any]",
            yaml.safe_load(Path(result["hermes_compose"]).read_text())["services"],
        )

    before = services(_site(tmp_path, None))
    ca = _root(tmp_path)
    host = _site(tmp_path, ca)
    bundle = git_ca.bundle_path(host)
    first = services(host)
    assert first["hermes-other"] == before["hermes-other"]
    dev = first["hermes-dev"]
    assert f"{bundle}:{git_ca.CONTAINER_PATH}:ro" in dev["volumes"]
    for key in ("GIT_SSL_CAINFO", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        assert dev["environment"][key] == git_ca.CONTAINER_PATH
    assert bundle.stat().st_mode & 0o777 == 0o644
    assert ca.stat().st_mode & 0o777 == 0o600
    assert ca.read_bytes() in bundle.read_bytes()
    assert len(ssl.create_default_context(cafile=str(bundle)).get_ca_certs()) > 1
    old = ca.read_bytes()
    _root(tmp_path / "new").replace(ca)
    ca.chmod(0o644)
    rotated = services(host)
    assert old not in bundle.read_bytes()
    assert (
        rotated["hermes-dev"]["labels"][git_ca.DIGEST_LABEL]
        != dev["labels"][git_ca.DIGEST_LABEL]
    )
    assert services(_site(tmp_path, None)) == before


@pytest.mark.parametrize("multi", [False, True])
def test_units(tmp_path: Path, multi: bool) -> None:
    host = _site(tmp_path, _root(tmp_path), runtime="host", multi=multi)
    units = tmp_path / "units"
    render.render_all(host, systemd_dir=units)
    path = git_ca.bundle_path(host)
    services = [p.read_text(encoding="utf-8") for p in units.glob("*.service")]
    assert sum(f"GIT_SSL_CAINFO={path}" in s for s in services) == 1
    clients = [s for s in services if "--git-url" in s]
    assert len(clients) == 2
    assert any(
        ("delivery_targets" if multi else "delivery.reconcile") in s for s in clients
    )
    for service in clients:
        assert f"--git-ca-file {path}" in service
        assert "SSL_CERT_FILE" not in service
        assert "REQUESTS_CA_BUNDLE" not in service


@pytest.fixture
def https(tmp_path: Path) -> Iterator[str]:
    _root(tmp_path)
    _run(
        tmp_path,
        "openssl",
        "req",
        "-newkey",
        "ec",
        "-pkeyopt",
        "ec_paramgen_curve:prime256v1",
        "-nodes",
        "-subj",
        "/CN=localhost",
        "-keyout",
        "server.key",
        "-out",
        "server.csr",
    )
    (tmp_path / "extensions").write_text(
        "subjectAltName=DNS:localhost\nauthorityKeyIdentifier=keyid\n",
        encoding="utf-8",
    )
    _run(
        tmp_path,
        "openssl",
        "x509",
        "-req",
        "-in",
        "server.csr",
        "-CA",
        "ca.pem",
        "-CAkey",
        "ca.key",
        "-CAcreateserial",
        "-extfile",
        "extensions",
        "-out",
        "server.pem",
    )
    public = tmp_path / "web"
    repos = public / "api/v1/user/repos"
    repos.parent.mkdir(parents=True)
    repos.write_text(json.dumps([{"permissions": {"push": False}}]), encoding="utf-8")
    _run(public, "git", "init", "--bare", "code.git")
    _run(public / "code.git", "git", "update-server-info")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tmp_path / "server.pem", tmp_path / "server.key")

    class Handler(SimpleHTTPRequestHandler):
        def do_HEAD(self) -> None:
            if self.path == "/":
                self.send_response(401)
                self.end_headers()
                return
            super().do_HEAD()

        def end_headers(self) -> None:
            if self.path.startswith("/api/"):
                self.send_header("X-Total-Count", "1")
            super().end_headers()

    with ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(Handler, directory=str(public))
    ) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            yield f"https://localhost:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.parametrize("case", ["valid", "wrong-host", "wrong-root"])
def test_git_and_doctor_https(tmp_path: Path, https: str, case: str) -> None:
    ca = _root(tmp_path / "wrong") if case == "wrong-root" else tmp_path / "ca.pem"
    url = https.replace("localhost", "127.0.0.1") if case == "wrong-host" else https
    site = _site(tmp_path, ca, url)
    assert git_ca.doctor_git_ca(site)[0].ok == (case == "valid")
    agent = tmp_path / "agent.token"
    agent.write_text("test", encoding="utf-8")
    assert forgejo_auth.check_permissions(site, agent).ok == (case == "valid")
    git_ca.render_bundle(site)
    with git_ca.doctor_cafile(site) as cafile:
        assert cafile == str(git_ca.bundle_path(site))
    assert forgejo_auth.check_permissions(site, agent).ok == (case == "valid")
    git_bin = (
        shutil.which("git", path="/usr/bin:/usr/local/bin:/bin")
        or shutil.which("git")
        or "git"
    )
    result = subprocess.run(  # noqa: S603 -- local test Git server
        [git_bin, "ls-remote", url + "/code.git"],
        env={
            "PATH": os.environ["PATH"],
            "GIT_SSL_CAINFO": str(git_ca.bundle_path(site)),
            "GIT_CONFIG_NOSYSTEM": "1",
        },
        timeout=10,
        capture_output=True,
        check=False,
    )
    if case == "valid":
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0


def test_bundle_inode_self_overwrite_removal_and_drift(tmp_path: Path) -> None:
    ca = _root(tmp_path)
    host = _site(tmp_path, ca)
    bundle = git_ca.bundle_path(host)
    git_ca.render_bundle(host)
    ino = bundle.stat().st_ino

    # Unchanged re-render preserves inode for Docker bind mounts.
    git_ca.render_bundle(host)
    assert bundle.stat().st_ino == ino

    # Mode drift fails doctor_cafile.
    bundle.chmod(0o600)
    with pytest.raises(ValueError, match="changed"):
        with git_ca.doctor_cafile(host):
            pass
    bundle.chmod(0o644)

    # Symlink drift fails doctor_cafile.
    backup = tmp_path / "backup.pem"
    bundle.rename(backup)
    bundle.symlink_to(backup)
    with pytest.raises(ValueError, match="changed"):
        with git_ca.doctor_cafile(host):
            pass
    bundle.unlink()
    backup.rename(bundle)

    # Rotating ca_file makes doctor_git_ca fail until next apply.
    _root(tmp_path / "rotated").replace(ca)
    ca.chmod(0o600)
    stale = git_ca.doctor_git_ca(host)
    assert stale[0].ok is False
    assert "apply" in stale[0].detail.lower()

    # Unsetting ca_file removes stale git-ca.pem so re-adding another CA works.
    git_ca.render_bundle(_site(tmp_path, None))
    assert not bundle.exists()
    with git_ca.doctor_cafile(host) as cafile:
        assert cafile is not None
        assert Path(cafile).is_file()

    # Self-overwrite guard rejects ca_file pointing at bundle_path.
    self_host = replace(host, git_provider=replace(host.git_provider, ca_file=bundle))
    with pytest.raises(ValueError, match="outside the generated bundle"):
        git_ca.render_bundle(self_host)


def test_reconcile_main_forwards_git_ca_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ca = str(tmp_path / "git-ca.pem")
    seen_git: dict[str, Any] = {}
    seen_pc: dict[str, Any] = {}

    def fake_provider(kind: str, git_url: str | None = None, **kwargs: Any) -> object:
        seen_git.update(kind=kind, git_url=git_url, **kwargs)
        return object()

    def fake_paperclip() -> object:
        seen_pc["called"] = True
        return object()

    monkeypatch.setattr(reconcile, "provider_from_cli", fake_provider)
    monkeypatch.setattr(reconcile, "paperclip_from_env", fake_paperclip)
    monkeypatch.setattr(hold, "exit_if_held", lambda _pc: None)
    monkeypatch.setattr(reconcile, "route_phase", lambda *_a, **_kw: {})
    monkeypatch.setattr(reconcile, "roster_for", lambda *_a, **_kw: {})
    monkeypatch.setattr(reconcile, "reconcile", lambda *_a, **_kw: {"ok": "yes"})
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "reconcile",
            "--git-provider",
            "forgejo",
            "--git-url",
            "https://git.example.test",
            "--git-ca-file",
            ca,
            "--repository",
            "team/code",
            "--company-id",
            "co",
            "--project-id",
            "one",
            "--reviewer-pool",
            "reviewer",
        ],
    )
    reconcile.main()
    assert seen_git["cafile"] == ca
    assert seen_pc == {"called": True}


def test_live_readers_forwards_git_ca_file_only_to_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ca = str(tmp_path / "git-ca.pem")
    seen_git: dict[str, Any] = {}
    seen_pc: dict[str, Any] = {}

    class FakePaperclip:
        def __init__(self, url: str, token: str, **kwargs: Any) -> None:
            seen_pc.update(url=url, token=token, **kwargs)

        def call(self, _path: str) -> list[Any]:
            return []

    def fake_create_provider(
        kind: str, origin: str, token: str, **kwargs: Any
    ) -> object:
        seen_git.update(kind=kind, origin=origin, token=token, **kwargs)
        return object()

    monkeypatch.setattr(pc_mod, "PaperclipClient", FakePaperclip)
    monkeypatch.setattr(gp_mod, "create_provider", fake_create_provider)
    advisory_readers.live_readers(
        advisory_readers.LiveSettings(
            paperclip_url="https://board.example.test",
            paperclip_token="pc-tok",  # noqa: S106 -- synthetic fixture token
            company_id="co",
            repo="team/code",
            git_url="https://git.example.test",
            git_token="git-tok",  # noqa: S106 -- synthetic fixture token
            git_provider="forgejo",
            git_ca_file=ca,
        )
    )
    assert seen_git["cafile"] == ca
    assert "cafile" not in seen_pc
