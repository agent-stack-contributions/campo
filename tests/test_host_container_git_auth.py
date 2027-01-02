"""Tests for container-mode read-only GitHub token mounts and wrapper scripts."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.common.constants import CheckResult
from control_plane.host import cli, config, container_ids, git_auth, render

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _host_with_github(tmp_path: Path, *, mode: int = 0o600) -> dict[str, Any]:
    token_file = tmp_path / "github.token"
    token_file.write_text("ghp_fixture_secret_must_stay_out\n", encoding="utf-8")
    token_file.chmod(mode)
    return {
        "name": "cloud-vm",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {"port": 3100, "public_url": "http://127.0.0.1:3100"},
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
                },
                {
                    "id": "designer",
                    "name": "Designer",
                    "role": "designer",
                    "port": 8643,
                    "model": {"provider": "openai-codex", "name": "gpt-5.4"},
                },
            ],
        },
        "git_provider": {
            "kind": "github",
            "repository": "acme/private-repo",
            "token_file": str(token_file),
        },
    }


def test_render_mounts_github_token_ro_and_respects_git_access_opt_out(
    tmp_path: Path,
) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _host_with_github(tmp_path)))
    rendered = render.render_all(cfg, repo_root=REPO_ROOT)
    compose = yaml.safe_load(
        Path(rendered["hermes_compose"]).read_text(encoding="utf-8")
    )

    eng = compose["services"]["hermes-engineer"]
    token_mount = (
        f"{tmp_path / 'github.token'}:{git_auth.CONTAINER_GITHUB_TOKEN_PATH}:ro"
    )
    bin_mount = f"{git_auth.git_auth_bin_dir(cfg.state_dir)}:{git_auth.CONTAINER_GIT_AUTH_BIN}:ro"
    assert token_mount in eng["volumes"]
    assert bin_mount in eng["volumes"]
    assert "GIT_ASKPASS" not in eng["environment"]
    assert eng["environment"]["GIT_CONFIG_COUNT"] == "2"
    assert eng["environment"]["GIT_CONFIG_KEY_0"] == "credential.helper"
    assert eng["environment"]["GIT_CONFIG_VALUE_0"] == ""
    assert eng["environment"]["GIT_CONFIG_KEY_1"] == "credential.helper"
    assert (
        eng["environment"]["GIT_CONFIG_VALUE_1"]
        == f"!sh {git_auth.CONTAINER_GIT_AUTH_BIN}/campo-git-credential"
    )
    assert eng["environment"]["GIT_TERMINAL_PROMPT"] == "0"
    assert "/opt/hermes/.venv/bin" in eng["environment"]["PATH"]
    assert eng["environment"]["PATH"].startswith(git_auth.CONTAINER_GIT_AUTH_BIN)
    assert "GITHUB_TOKEN" not in eng["environment"]
    assert "GH_TOKEN" not in eng["environment"]
    assert "ghp_fixture_secret_must_stay_out" not in str(eng)

    des = compose["services"]["hermes-designer"]
    assert token_mount not in des["volumes"]
    assert bin_mount not in des["volumes"]
    assert "GIT_ASKPASS" not in des["environment"]
    assert "GIT_CONFIG_COUNT" not in des["environment"]
    assert "PATH" not in des["environment"]


def test_credential_helper_and_gh_wrapper_scope_host_and_fail_loudly(
    tmp_path: Path,
) -> None:
    token_file = tmp_path / "github.token"
    token_file.write_text("ghp_unit_test_tok\n", encoding="utf-8")
    bin_dir = git_auth.write_container_git_auth_scripts(
        tmp_path / "state",
        git_host="github.com",
        token_path=str(token_file),
        wrapper_dir=str(git_auth.git_auth_bin_dir(tmp_path / "state")),
    )
    cred_script = bin_dir / "campo-git-credential"
    gh_script = bin_dir / "gh"
    assert cred_script.is_file()
    assert stat.S_IMODE(cred_script.stat().st_mode) == 0o644
    assert gh_script.is_file()
    assert stat.S_IMODE(gh_script.stat().st_mode) == 0o755
    if shutil.which("shellcheck"):
        for script in (cred_script, gh_script):
            subprocess.run(  # noqa: S603 -- fixed shellcheck binary
                ["shellcheck", str(script)],  # noqa: S607 -- PATH lookup
                check=True,
                capture_output=True,
                text=True,
            )

    helper = str(cred_script)
    git_env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "LC_ALL": "C",
        **git_auth.git_credential_env("github", helper),
    }
    fill = subprocess.run(  # noqa: S603 -- system git with credential env
        [
            shutil.which("git", path="/usr/bin:/usr/local/bin:/bin") or "git",
            "credential",
            "fill",
        ],
        input="protocol=https\nhost=github.com\n\n",
        env=git_env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "username=x-access-token" in fill.stdout
    assert "password=ghp_unit_test_tok" in fill.stdout

    # Non-matching, plaintext HTTP, or spoofed hosts MUST emit nothing.
    for req in (
        "protocol=https\nhost=evil.example.net\n\n",
        "protocol=https\nhost=evilgithub.com\n\n",
        "protocol=https\nhost=github.com.evil.test\n\n",
        "protocol=https\nhost=github.com@evil.test\n\n",
        "protocol=https\nhost=evil.test/github.com\n\n",
        "protocol=https\nhost=evil.test?github.com\n\n",
        "protocol=http\nhost=github.com\n\n",
    ):
        evil_proc = subprocess.run(  # noqa: S603 -- generated credential helper
            ["sh", helper, "get"],  # noqa: S607 -- POSIX sh
            input=req,
            check=True,
            capture_output=True,
            text=True,
        )
        assert evil_proc.stdout == "", req

    # gh wrapper scrubs wrapper dir, exits 127 when real gh missing, and sets GH_TOKEN.
    gh_wrapper = str(bin_dir / "gh")
    missing_gh = subprocess.run(  # noqa: S603 -- generated gh wrapper
        [gh_wrapper, "repo", "view"],
        env={"PATH": str(bin_dir)},
        check=False,
        capture_output=True,
        text=True,
    )
    assert missing_gh.returncode == 127

    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    fake_gh = fake_bin / "gh"
    fake_gh.write_text('#!/bin/sh\nprintf "%s\\n" "${GH_TOKEN:-}"\n', encoding="utf-8")
    os.chmod(fake_gh, 0o755)  # noqa: S103 -- temp test fixture binary
    ok_gh = subprocess.run(  # noqa: S603 -- generated gh wrapper
        [gh_wrapper, "auth", "status"],
        env={"PATH": f"{bin_dir}:{fake_bin}:/usr/bin:/bin"},
        check=True,
        capture_output=True,
        text=True,
    )
    assert ok_gh.stdout.strip() == "ghp_unit_test_tok"

    # Missing token file MUST fail loudly without printing credentials.
    missing_bin = git_auth.write_container_git_auth_scripts(
        tmp_path / "missing-state",
        git_host="github.com",
        token_path=str(tmp_path / "does-not-exist.token"),
        wrapper_dir=str(git_auth.git_auth_bin_dir(tmp_path / "missing-state")),
    )
    miss_pw = subprocess.run(  # noqa: S603 -- generated credential helper
        ["sh", str(missing_bin / "campo-git-credential"), "get"],  # noqa: S607
        input="protocol=https\nhost=github.com\n\n",
        check=False,
        capture_output=True,
        text=True,
    )
    assert miss_pw.returncode != 0
    assert miss_pw.stdout == ""
    miss_gh = subprocess.run(  # noqa: S603 -- generated gh wrapper
        [str(missing_bin / "gh"), "auth", "status"],
        env={"PATH": f"{missing_bin}:{fake_bin}:/usr/bin:/bin"},
        check=False,
        capture_output=True,
        text=True,
    )
    assert miss_gh.returncode != 0
    assert miss_gh.stdout == ""

    # Unreadable (mode 0000) token file MUST fail loudly for non-root callers.
    if os.geteuid() != 0:
        unreadable = tmp_path / "unreadable.token"
        unreadable.write_text("ghp_should_not_leak\n", encoding="utf-8")
        unreadable.chmod(0o000)
        try:
            unr_bin = git_auth.write_container_git_auth_scripts(
                tmp_path / "unr-state",
                git_host="github.com",
                token_path=str(unreadable),
                wrapper_dir=str(git_auth.git_auth_bin_dir(tmp_path / "unr-state")),
            )
            unr_pw = subprocess.run(  # noqa: S603 -- generated credential helper
                ["sh", str(unr_bin / "campo-git-credential"), "get"],  # noqa: S607
                input="protocol=https\nhost=github.com\n\n",
                check=False,
                capture_output=True,
                text=True,
            )
            assert unr_pw.returncode != 0
            assert unr_pw.stdout == ""
            unr_gh = subprocess.run(  # noqa: S603 -- generated gh wrapper
                [str(unr_bin / "gh"), "auth", "status"],
                env={"PATH": f"{unr_bin}:{fake_bin}:/usr/bin:/bin"},
                check=False,
                capture_output=True,
                text=True,
            )
            assert unr_gh.returncode != 0
            assert unr_gh.stdout == ""
        finally:
            unreadable.chmod(0o600)


def test_doctor_checks_0600_mode_and_owner_on_container_github_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "HTTP 200"))
    monkeypatch.setattr(cli, "_tcp_open", lambda _host, _port: True)

    cfg_bad = config.load(
        _write_yaml(tmp_path / "bad.yml", _host_with_github(tmp_path, mode=0o644))
    )
    res_bad = {r.component: r for r in cli.run_doctor(cfg_bad)}
    assert res_bad["git_provider:github:mode"].ok is False

    cfg_ok = config.load(
        _write_yaml(tmp_path / "ok.yml", _host_with_github(tmp_path, mode=0o600))
    )
    res_ok = {r.component: r for r in cli.run_doctor(cfg_ok)}
    assert res_ok["git_provider:github:mode"].ok is True

    monkeypatch.setattr(container_ids, "profile_host_ids", lambda _p: (12345, 12345))
    res_uid = {r.component: r for r in cli.run_doctor(cfg_ok)}
    assert res_uid["git_provider:github:owner:engineer"].ok is False


def test_gh_wrapper_sets_gh_host_for_ghes_and_preserves_explicit(
    tmp_path: Path,
) -> None:
    token_file = tmp_path / "github.token"
    token_file.write_text("ghp_unit_test_tok\n", encoding="utf-8")
    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    fake_gh = fake_bin / "gh"
    # Print GH_TOKEN, GH_ENTERPRISE_TOKEN and GH_HOST so the test can tell
    # which token variable gh would actually read for the effective host.
    fake_gh.write_text(
        '#!/bin/sh\nprintf "%s|%s|%s\\n" "${GH_TOKEN:-}" "${GH_ENTERPRISE_TOKEN:-}" "${GH_HOST:-}"\n',
        encoding="utf-8",
    )
    os.chmod(fake_gh, 0o755)  # noqa: S103 -- temp test fixture binary

    def run_wrapper(bin_dir: Path, **extra_env: str) -> str:
        proc = subprocess.run(  # noqa: S603 -- generated gh wrapper
            [str(bin_dir / "gh"), "repo", "view"],
            env={"PATH": f"{bin_dir}:{fake_bin}:/usr/bin:/bin", **extra_env},
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()

    def write(state: str, host: str) -> Path:
        return git_auth.write_container_git_auth_scripts(
            tmp_path / state,
            git_host=host,
            token_path=str(token_file),
            wrapper_dir=str(git_auth.git_auth_bin_dir(tmp_path / state)),
        )

    # GitHub Enterprise Server host: gh reads GH_ENTERPRISE_TOKEN, not
    # GH_TOKEN (see `gh help environment`), so the wrapper must export
    # GH_HOST and the file token in the enterprise variable.
    assert (
        run_wrapper(write("ghes-state", "ghe.example.test"))
        == "|ghp_unit_test_tok|ghe.example.test"
    )

    # An explicitly set GH_HOST naming a different host must not receive
    # this host's file token: inject nothing and let gh use its own
    # config or environment.
    assert (
        run_wrapper(
            write("ghes-state", "ghe.example.test"), GH_HOST="operator.example.test"
        )
        == "||operator.example.test"
    )
    assert (
        run_wrapper(write("ghes-state", "ghe.example.test"), GH_HOST="github.com")
        == "||github.com"
    )
    # The same host in a different case still matches the configured
    # host, so the file token is injected for it.
    assert (
        run_wrapper(write("ghes-state", "ghe.example.test"), GH_HOST="GHE.EXAMPLE.TEST")
        == "|ghp_unit_test_tok|GHE.EXAMPLE.TEST"
    )
    # *.github.com normalizes to github.com in gh, so it uses GH_TOKEN.
    assert (
        run_wrapper(write("www-state", "www.github.com"))
        == "ghp_unit_test_tok||www.github.com"
    )

    # An already-set enterprise token is preserved.
    assert (
        run_wrapper(
            write("ghes-state", "ghe.example.test"),
            GH_ENTERPRISE_TOKEN="explicit-ent",  # noqa: S106 -- fake test token
        )
        == "|explicit-ent|ghe.example.test"
    )

    # *.ghe.com is a github.com-family host: GH_TOKEN, not the enterprise var.
    assert (
        run_wrapper(write("ghe-state", "acme.ghe.com"))
        == "ghp_unit_test_tok||acme.ghe.com"
    )

    # github.com stays implicit so gh's own default applies.
    assert run_wrapper(write("com-state", "github.com")) == "ghp_unit_test_tok||"


def test_doctor_warns_on_noexec_state_dir_for_github_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _host_with_github(tmp_path)
    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))
    noexec_bit = 8
    monkeypatch.setattr(os, "ST_NOEXEC", noexec_bit, raising=False)
    monkeypatch.setattr(
        os, "statvfs", lambda _p: type("S", (), {"f_flag": noexec_bit})()
    )

    gh_checks = {r.component: r for r in git_auth.doctor_container_git_auth(cfg)}
    warn = gh_checks["git_provider:github:noexec"]
    assert warn.ok is True
    assert warn.warning is True
    assert "noexec" in warn.detail

    agent_token = tmp_path / "agent.token"
    agent_token.write_text("fixture-only\n", encoding="utf-8")
    agent_token.chmod(0o600)
    raw["git_provider"] = {
        "kind": "forgejo",
        "url": "https://forge.example",
        "agent_token_file": str(agent_token),
    }
    fg_cfg = config.load(_write_yaml(tmp_path / "fg.yml", raw))
    monkeypatch.setattr(
        git_auth,
        "check_permissions",
        lambda *_a: CheckResult("git_provider:forgejo:permissions", "ok", True, "ok"),
    )
    fg_checks = git_auth.doctor_container_git_auth(fg_cfg)
    assert all("noexec" not in c.component for c in fg_checks)
