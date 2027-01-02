"""Verify forgejo_auth askpass credentials and check_permissions on real Forgejo."""

from __future__ import annotations

import http.client
import os
import secrets
import shutil
import ssl
import stat
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from control_plane.host import config, forgejo_auth, git_auth
from control_plane.sandbox.handoff import git

from .native import command

_SLUG = "sample-studio/example-project"


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _site(tmp_path: Path, url: str) -> dict[str, Any]:
    token_file = tmp_path / "agent.token"
    token_file.write_text("fixture-only-agent-value\n", encoding="utf-8")
    token_file.chmod(0o600)
    return {
        "name": "cloud-vm",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {
            "port": 3100,
            "public_url": "http://127.0.0.1:3100",
            "company_id": "company",
            "project_id": "project",
        },
        "hermes": {
            "runtime": "container",
            "profiles": [
                {
                    "id": "engineer",
                    "name": "Engineer",
                    "role": "engineer",
                    "port": 8642,
                    "model": {"provider": "openai-codex", "name": "gpt-5.4"},
                    "git_access": True,
                }
            ],
        },
        "git_provider": {
            "kind": "forgejo",
            "url": url,
            "agent_token_file": str(token_file),
        },
    }


def _make_ip_san_ca(directory: Path) -> tuple[Path, Path, Path]:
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
        "subjectAltName=IP:127.0.0.1\n",
        encoding="utf-8",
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


def _proxy_handler(upstream: str) -> type[BaseHTTPRequestHandler]:
    target = urlsplit(upstream)

    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            pass

        def _forward(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length) if length else None
            headers = {
                k: v
                for k, v in self.headers.items()
                if k.lower() not in ("host", "connection")
            }
            conn = http.client.HTTPConnection(
                target.hostname or "127.0.0.1", target.port or 80, timeout=15
            )
            try:
                conn.request(self.command, self.path, body=body, headers=headers)
                resp = conn.getresponse()
                data = resp.read()
                self.send_response(resp.status, resp.reason)
                for key, value in resp.getheaders():
                    if key.lower() not in ("transfer-encoding", "connection"):
                        self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            finally:
                conn.close()

        do_GET = _forward
        do_POST = _forward
        do_HEAD = _forward

    return Proxy


def _create_ro_bot(forge: Any) -> str:
    bot = "fixture-ro-bot"
    command(
        [
            "docker",
            "exec",
            forge.name,
            "forgejo",
            "admin",
            "user",
            "create",
            "--username",
            bot,
            "--password",
            secrets.token_hex(24),
            "--email",
            "ro-bot@example.org",
            "--must-change-password=false",
        ]
    )
    token = command(
        [
            "docker",
            "exec",
            forge.name,
            "forgejo",
            "admin",
            "user",
            "generate-access-token",
            "--username",
            bot,
            "--token-name",
            "ro-browse",
            "--scopes",
            "read:repository,read:user",
            "--raw",
        ]
    ).splitlines()[-1]
    status, _ = forge.api(
        "owner",
        "PUT",
        f"/repos/{_SLUG}/collaborators/{bot}",
        {"permission": "read"},
    )
    assert status == 204
    return str(token)


def _run_git(
    env: dict[str, str], cwd: Path, *args: str
) -> subprocess.CompletedProcess[str]:
    # Prefer system git so an isolated HOME cannot break user-local git shims.
    git_bin = (
        shutil.which("git", path="/usr/bin:/usr/local/bin:/bin")
        or shutil.which("git")
        or "git"
    )
    return subprocess.run(  # noqa: S603 -- local TLS proxy to real Forgejo
        [git_bin, *args],
        env=env,
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
        timeout=15,
    )


def test_real_forgejo_askpass_and_permissions(forge: Any, tmp_path: Path) -> None:
    """Real Forgejo accepts x-access-token read, denies push, and scopes /user/repos."""
    seed = tmp_path / "seed"
    forge.git("owner", "clone", f"{forge.origin}/{_SLUG}.git", str(seed))
    git(seed, "config", "user.name", "Fixture")
    git(seed, "config", "user.email", "fixture@example.test")
    (seed / "README.md").write_text("seed\n", encoding="utf-8")
    git(seed, "add", "README.md")
    git(seed, "commit", "-m", "seed")
    forge.git("owner", "push", "origin", "main", cwd=seed)

    bot_token = _create_ro_bot(forge)
    raw = _site(tmp_path, forge.origin)
    token_file = tmp_path / "agent.token"
    token_file.write_text(bot_token + "\n", encoding="utf-8")
    token_file.chmod(0o600)
    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))

    ro_check = forgejo_auth.check_permissions(cfg, token_file)
    assert ro_check.ok is True
    assert ro_check.warning is False
    assert "0 of 1 visible repositories" in ro_check.detail

    owner_file = tmp_path / "owner.token"
    owner_file.write_text(forge.tokens["owner"] + "\n", encoding="utf-8")
    owner_file.chmod(0o600)
    rw_check = forgejo_auth.check_permissions(cfg, owner_file)
    assert rw_check.ok is True
    assert rw_check.warning is True

    ca, cert, key = _make_ip_san_ca(tmp_path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    with HTTPServer(("127.0.0.1", 0), _proxy_handler(forge.origin)) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        origin = f"https://127.0.0.1:{server.server_port}"
        cred_dir = forgejo_auth.write_credential_helper(
            tmp_path / "bin", origin, str(token_file)
        )
        helper = cred_dir / "campo-git-credential"
        assert stat.S_IMODE(helper.stat().st_mode) == 0o644
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "GIT_SSL_CAINFO": str(ca),
            "LC_ALL": "C",
            **git_auth.git_credential_env("forgejo", str(helper)),
        }
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            ls = _run_git(env, seed, "ls-remote", f"{origin}/{_SLUG}.git", "HEAD")
            assert ls.returncode == 0, ls.stderr
            assert "HEAD" in ls.stdout
            push = _run_git(
                env, seed, "push", f"{origin}/{_SLUG}.git", "HEAD:refs/heads/ro-denied"
            )
            assert push.returncode != 0
            assert "403" in push.stderr or "denied" in push.stderr.lower()
        finally:
            server.shutdown()
            thread.join()
