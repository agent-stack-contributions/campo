"""Verify role-scoped Git credential config and token scope reissue (CAM-20)."""

import os
import subprocess
from typing import Any

import pytest

from tests.test_forgejo_agent_access import KEY, reconciler
from tests.test_forgejo_agent_access import service as agent_service


@pytest.fixture(name="forge_service")
def _forge_service():
    wrapped: Any = agent_service
    yield from wrapped.__wrapped__()


def test_git_credential_helper_is_a_profile_git_config_without_the_token(forge_service):
    fixture, _ = forge_service
    dev = reconciler(forge_service)
    dev.git_origin = "http://forgejo:3000"
    dev.enroll()
    env = fixture.profiles[dev.e.profile][1]
    text = fixture.files[dev.e.profile, dev.git_config_path]
    assert text.startswith('[credential "http://forgejo:3000"]')
    assert dev.e.login in text
    assert f"${KEY}" in text
    assert env[KEY] not in text
    assert not any(name.startswith("GIT_CONFIG") for name in env)
    dev.retire()
    assert fixture.files[dev.e.profile, dev.git_config_path] == ""


def test_hermes_env_writer_refuses_git_config_names_so_enrollment_never_uses_them():
    config = pytest.importorskip("hermes_cli.config")
    with pytest.raises(ValueError, match="denylist"):
        config.validate_env_var_name_for_write("GIT_CONFIG_COUNT")


def test_git_config_makes_git_sign_in_with_the_env_token(forge_service, tmp_path):
    dev = reconciler(forge_service)
    dev.git_origin = "http://forgejo:3000"
    path = tmp_path / "gitconfig"
    path.write_text(dev.git_config)
    env = {"GIT_CONFIG_GLOBAL": str(path), "GIT_CONFIG_NOSYSTEM": "1", KEY: "t" * 40}
    result = subprocess.run(
        ["git", "credential", "fill"],  # noqa: S607
        input="protocol=http\nhost=forgejo:3000\n\n",
        capture_output=True,
        text=True,
        env={**os.environ, **env},
        check=False,
        timeout=10,
    )
    assert f"username={dev.e.login}" in result.stdout
    assert "password=" + "t" * 40 in result.stdout


def test_token_with_missing_scope_is_reissued(forge_service):
    fixture, _ = forge_service
    dev = reconciler(forge_service)
    dev.enroll()
    assert fixture.last_token_id == 1
    fixture.scopes = ["write:repository"]  # as listed for a token from before CAM-20
    dev.enroll()
    assert fixture.last_token_id == 2
    fixture.scopes = ["write:repository", "write:issue", "read:user"]
    dev.enroll()
    assert fixture.last_token_id == 2
    assert dev.usable(fixture.profiles[dev.e.profile][1][KEY])
