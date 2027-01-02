"""Exercise connected Forgejo access without real credentials or a network."""

import base64
import os
import shutil
import ssl
import stat
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.clients.forgejo import ForgejoClient
from control_plane.clients.http import Response
from control_plane.host import (
    cli,
    config,
    container_ids,
    env_checks,
    forgejo_auth,
    git_auth,
    render,
)
from tests.test_host_container_git_auth import REPO_ROOT, _host_with_github, _write_yaml
from tests.test_project_check_tls import make_ip_san_ca


def _site(tmp_path: Path) -> dict[str, Any]:
    site = _host_with_github(tmp_path)
    site["paperclip"].update(company_id="company", project_id="project")
    site["git_provider"] = {
        "kind": "forgejo",
        "url": "https://forge.example",
        "agent_token_file": "agent.token",
    }
    path = tmp_path / "agent.token"
    path.write_text("fixture-only-agent-value\n")
    path.chmod(0o600)
    return site


def test_browsing_and_explicit_targets(tmp_path: Path) -> None:
    raw = _site(tmp_path)
    path = tmp_path / "site.yml"
    cfg = config.load(_write_yaml(path, raw))
    assert not cfg.delivery.enabled
    assert not cfg.scorecard.enabled
    assert not cfg.delivery.targets
    assert not cfg.git_provider.repository
    for service in ("delivery", "scorecard"):
        with pytest.raises(ValueError, match="repository"):
            config.load(_write_yaml(path, {**raw, service: {"enabled": True}}))
    raw["git_provider"]["token_file"] = str(tmp_path / "github.token")
    raw["delivery"] = {
        "targets": [
            {"project_id": "one", "repository": "org/one"},
            {"project_id": "two", "repository": "org/two"},
        ]
    }
    raw["hiring"] = {"enabled": True}
    cfg = config.load(_write_yaml(path, raw))
    assert cfg.delivery.enabled
    assert len(cfg.delivery.targets) == 2
    units = tmp_path / "units"
    assets = render.render_all(cfg, repo_root=REPO_ROOT, systemd_dir=units)
    compose = Path(assets["hermes_compose"]).read_text()
    services = yaml.safe_load(compose)["services"]
    engineer = services["hermes-engineer"]
    assert (
        f"{tmp_path}/agent.token:/run/secrets/forgejo.token:ro" in engineer["volumes"]
    )
    assert "GIT_ASKPASS" not in engineer["environment"]
    assert engineer["environment"]["GIT_CONFIG_COUNT"] == "2"
    assert (
        engineer["environment"]["GIT_CONFIG_VALUE_1"]
        == f"!python3 {git_auth.CONTAINER_GIT_AUTH_BIN}/campo-git-credential"
    )
    assert "PATH" not in engineer["environment"]
    assert "github.token" not in compose
    assert "git-auth" not in str(services["hermes-designer"])
    assert "agent.token" not in str(services["hermes-designer"])
    slots = Path(assets["hire_compose"]).read_text()
    assert "agent.token" not in slots
    assert "GIT_ASKPASS" not in slots
    assert "GIT_CONFIG_COUNT" not in slots
    scripts = git_auth.ensure_auth_scripts_if_needed(cfg)
    assert scripts
    assert not (scripts / "gh").exists()
    unit_text = "".join(p.read_text() for p in units.glob("*.service"))
    assert "github.token" in unit_text
    assert "agent.token" not in unit_text
    output = compose + slots + unit_text + str(cli._plan_payload(cfg))
    assert "fixture-only-agent-value" not in output
    assert "ghp_fixture_secret_must_stay_out" not in output


@pytest.mark.parametrize("problem", ["missing", "absent", "http"])
def test_fail_closed(
    tmp_path: Path, problem: str, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = _site(tmp_path)
    provider = raw["git_provider"]
    provider.update(
        {
            "repository": "org/project",
            "token_file": "github.token",
            "token_env": "FORGEJO_TOKEN",
        }
    )
    if problem == "missing":
        del provider["agent_token_file"]
    elif problem == "absent":
        (tmp_path / "agent.token").unlink()
    else:
        provider["url"] = "http://forge.example"
    raw.update(delivery={"enabled": False}, scorecard={"enabled": False})
    path = _write_yaml(tmp_path / "site.yml", raw)
    cfg = config.load(path)
    message = "HTTPS" if problem == "http" else "agent_token_file"
    cli.main(["plan", str(path)])
    assert message in capsys.readouterr().out
    cli.main(["apply", str(path), "--render-only"])
    result = capsys.readouterr()
    assert message in result.err
    compose = Path(yaml.safe_load(result.out)["hermes_compose"]).read_text()
    assert "GIT_ASKPASS" not in compose
    assert "GIT_CONFIG_COUNT" not in compose
    assert "github.token" not in compose
    assert "agent.token" not in compose
    assert not git_auth.doctor_container_git_auth(cfg)[0].ok


def test_separate_files_and_forgejo_only(tmp_path: Path) -> None:
    raw = _site(tmp_path)
    (tmp_path / "alias").symlink_to(tmp_path / "agent.token")
    raw["git_provider"]["token_file"] = str(tmp_path / "alias")
    with pytest.raises(ValueError, match="separate"):
        config.load(_write_yaml(tmp_path / "site.yml", raw))
    raw["git_provider"]["kind"] = "github"
    with pytest.raises(ValueError, match="requires kind"):
        config.load(_write_yaml(tmp_path / "site.yml", raw))


@pytest.mark.parametrize(
    ("origin", "requested", "allowed"),
    [
        ("forge.example", "forge.example:443", True),
        ("forge.example:443", "forge.example", True),
        ("forge.example:8443", "forge.example:8443", True),
        ("forge.example:8443", "forge.example", False),
        ("forge.example", "forge.example:8443", False),
        ("forge.example", "other.example", False),
    ],
)
def test_git_prompts(
    tmp_path: Path, origin: str, requested: str, allowed: bool
) -> None:
    _site(tmp_path)
    directory = forgejo_auth.write_credential_helper(
        tmp_path / "bin", f"https://{origin}", str(tmp_path / "agent.token")
    )
    helper = directory / "campo-git-credential"
    assert stat.S_IMODE(helper.stat().st_mode) == 0o644
    git_bin = shutil.which("git", path="/usr/bin:/usr/local/bin:/bin") or "git"
    for scheme in ("https", "http"):
        result = subprocess.run(  # noqa: S603 -- system git with credential env
            [git_bin, "credential", "fill"],
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(tmp_path),
                "LC_ALL": "C",
                **git_auth.git_credential_env("forgejo", str(helper)),
            },
            input=f"url={scheme}://{requested}/org/repo.git\n\n",
            text=True,
            capture_output=True,
            check=False,
            cwd=tmp_path,
        )
        if allowed and scheme == "https":
            assert result.returncode == 0
            assert "username=x-access-token" in result.stdout
            assert "password=fixture-only-agent-value" in result.stdout
        else:
            assert result.returncode != 0
            assert not result.stdout


@pytest.mark.parametrize("push", [True, False])
def test_account_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, push: bool
) -> None:
    raw = _site(tmp_path)
    cfg = config.load(_write_yaml(tmp_path / "site.yml", raw))
    monkeypatch.setattr(
        container_ids, "profile_host_ids", lambda _: (os.getuid(), os.getgid())
    )

    def request(_client: Any, method: str, path: str) -> Response:
        assert method == "GET"
        assert path.startswith("/user/repos?")
        return Response(
            200,
            [{"permissions": {"push": push and "page=2" in path}}],
            {"x-total-count": "2"},
        )

    monkeypatch.setattr(ForgejoClient, "request", request)
    check = git_auth.doctor_container_git_auth(cfg)[-1]
    assert check.ok
    assert check.warning == push
    assert "not token scope" in check.check
    (tmp_path / "agent.token").chmod(0o644)
    monkeypatch.setattr(
        container_ids, "profile_host_ids", lambda _: (os.getuid() + 1, 12345)
    )
    assert [r.ok for r in git_auth.doctor_container_git_auth(cfg)] == [False, False]


def test_doctor_names_required_scope_on_forbidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config.load(_write_yaml(tmp_path / "site.yml", _site(tmp_path)))

    def request(_client: Any, method: str, path: str) -> Response:
        assert method == "GET"
        assert path.startswith("/user/repos?")
        return Response(403, {"message": "private response"}, {})

    monkeypatch.setattr(ForgejoClient, "request", request)
    check = forgejo_auth.check_permissions(cfg, tmp_path / "agent.token")
    assert not check.ok
    assert "read:user" in check.detail
    assert "403" in check.detail
    assert "private response" not in check.detail


def test_read_only_git_over_https(tmp_path: Path) -> None:
    """Use Git's own HTTPS transport against two read-only test repositories."""
    _site(tmp_path)
    ca, cert, key = make_ip_san_ca(tmp_path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    reads: set[str] = set()
    denied: set[str] = set()
    expected = (
        "Basic " + base64.b64encode(b"x-access-token:fixture-only-agent-value").decode()
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            pass

        def do_GET(self) -> None:
            if self.headers.get("Authorization") != expected:
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.send_header("WWW-Authenticate", 'Basic realm="fixture"')
                self.end_headers()
                return
            repo, _, service = self.path.partition("/info/refs?service=")
            if service == "git-receive-pack":
                denied.add(repo)
                self.send_error(403)
                return
            reads.add(repo)
            body = (
                b"1" * 40 + b"\trefs/heads/main\n"
                if service == "git-upload-pack"
                else b"ref: refs/heads/main\n"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        origin = f"https://127.0.0.1:{server.server_port}"
        directory = forgejo_auth.write_credential_helper(
            tmp_path / "bin", origin, str(tmp_path / "agent.token")
        )
        helper = directory / "campo-git-credential"
        assert stat.S_IMODE(helper.stat().st_mode) == 0o644
        git_bin = shutil.which("git", path="/usr/bin:/usr/local/bin:/bin") or "git"
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "LC_ALL": "C",
            "GIT_SSL_CAINFO": str(ca),
            **git_auth.git_credential_env("forgejo", str(helper)),
        }
        env.update(
            GIT_AUTHOR_NAME="Fixture",
            GIT_AUTHOR_EMAIL="test@example.org",
            GIT_COMMITTER_NAME="Fixture",
            GIT_COMMITTER_EMAIL="test@example.org",
        )
        for args in (["init"], ["commit", "--allow-empty", "-m", "test"]):
            subprocess.run(  # noqa: S603 -- disposable repo
                [git_bin, *args],
                cwd=tmp_path,
                env=env,
                check=True,
                capture_output=True,
            )
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            for repo in ("/org/one.git", "/org/two.git"):
                for verb in ("ls-remote", "push"):
                    result = subprocess.run(  # noqa: S603 -- test server on loopback only
                        [git_bin, verb, origin + repo, "HEAD"],
                        env=env,
                        cwd=tmp_path,
                        text=True,
                        capture_output=True,
                        check=False,
                        timeout=10,
                    )
                    if verb == "ls-remote":
                        assert result.returncode == 0
                        assert "HEAD" in result.stdout
                    else:
                        assert result.returncode != 0
                        assert "403" in result.stderr
                assert repo in reads
                assert repo in denied
        finally:
            server.shutdown()
            thread.join()


def test_doctor_delivery_token_skip_and_require_rules(tmp_path: Path) -> None:
    agent_only = config.load(_write_yaml(tmp_path / "agent.yml", _site(tmp_path)))
    assert env_checks.doctor_delivery_token(agent_only) == []

    # Configuring token_file checks host credentials even without delivery.
    with_token = _site(tmp_path)
    with_token["git_provider"]["token_file"] = str(tmp_path / "github.token")
    res = env_checks.doctor_delivery_token(
        config.load(_write_yaml(tmp_path / "tok.yml", with_token))
    )
    assert len(res) == 1
    assert res[0].ok is True
    assert res[0].component == "git_provider:forgejo"

    # Enabling delivery requires host credentials.
    with_delivery = _site(tmp_path)
    with_delivery["git_provider"]["repository"] = "org/app"
    with_delivery["delivery"] = {"enabled": True}
    res_dl = env_checks.doctor_delivery_token(
        config.load(_write_yaml(tmp_path / "dl.yml", with_delivery))
    )
    assert len(res_dl) == 1
    assert res_dl[0].ok is False

    # Enabling scorecard also requires host credentials.
    with_scorecard = _site(tmp_path)
    with_scorecard["git_provider"]["repository"] = "org/app"
    with_scorecard["scorecard"] = {"enabled": True}
    res_sc = env_checks.doctor_delivery_token(
        config.load(_write_yaml(tmp_path / "sc.yml", with_scorecard))
    )
    assert len(res_sc) == 1
    assert res_sc[0].ok is False
