"""Exercise private-file publication and recovery on sandbox retries."""

import os
import secrets
import stat
from unittest.mock import Mock, call

import pytest

from control_plane.sandbox import install, services, settings
from control_plane.sandbox.install_inventory import prepare_dispatch_tls


@pytest.mark.parametrize("blank", ["", " \t\n"])
def test_blank_owner_password_is_replaced(guest, monkeypatch, blank):
    install.PRIVATE.mkdir()
    path = install.PRIVATE / "paperclip-password"
    path.write_text(blank)
    path.chmod(0o644)
    generate = Mock(return_value="fixture-password")
    monkeypatch.setattr(secrets, "token_hex", generate)

    assert install.token(path.name) == "fixture-password"
    assert install.token(path.name) == "fixture-password"
    generate.assert_called_once_with(24)
    assert path.read_text() == "fixture-password\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("blank", [None, "", " \t\n"])
def test_reporting_key_retry_after_interrupted_publication(
    tmp_path, monkeypatch, blank
):
    path = tmp_path / "paperclip-reporting-key"
    if blank is not None:
        path.write_text(blank)
    api = services.Api("http://127.0.0.1")
    issue_key = Mock(side_effect=[{"token": "first-key"}, {"token": "retry-key"}])
    monkeypatch.setattr(api, "call", issue_key)
    monkeypatch.setattr(
        services, "find_or_create", Mock(return_value={"id": "fixture"})
    )

    def interrupt(source, target):
        assert issue_key.call_count == 1
        assert target == path
        assert source.read_text() == "first-key"
        assert stat.S_IMODE(source.stat().st_mode) == 0o600
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(type(path), "replace", interrupt)
        with pytest.raises(KeyboardInterrupt):
            services.enroll_agent(api, "company", "project", tmp_path, "gateway-key")
    assert (path.read_text() if path.exists() else None) == blank
    assert set(tmp_path.iterdir()) == ({path} if blank is not None else set())

    for _ in range(2):
        assert services.enroll_agent(
            api, "company", "project", tmp_path, "gateway-key"
        ) == ("fixture", "retry-key")
    assert (
        issue_key.call_args_list
        == [
            call(
                "/api/agents/fixture/keys",
                {
                    "name": "Sandbox project reporting",
                    "scope": {"kind": "task_bridge", "projectId": "project"},
                },
            )
        ]
        * 2
    )
    assert path.read_text() == "retry-key"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_failed_flush_keeps_previous_private_file(tmp_path, monkeypatch):
    path = tmp_path / "gateway-key"
    settings.atomic_text(path, "previous-key")
    monkeypatch.setattr(os, "fsync", Mock(side_effect=OSError("fsync failed")))

    with pytest.raises(OSError, match="fsync failed"):
        settings.atomic_text(path, "replacement-key")
    assert path.read_text() == "previous-key"
    assert list(tmp_path.iterdir()) == [path]


def test_blank_instance_marker_still_requires_an_empty_disk(guest, monkeypatch):
    path = guest / "instance-id"
    path.write_text(" \n")
    docker = Mock(return_value="old-container")
    monkeypatch.setattr(install, "run", docker)
    with pytest.raises(RuntimeError, match="unfinished Campo setup"):
        install.admit_instance("first", prepared=False)
    assert path.read_text() == " \n"

    docker.return_value = ""
    install.admit_instance("first", prepared=False)
    assert path.read_text() == "first\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_resume_recovers_blank_model_key_from_hermes_env(guest):
    install.PRIVATE.mkdir()
    path = install.PRIVATE / "model-key"
    path.write_text(" \t\n")
    (install.PRIVATE / "hermes.env").write_text(
        f"{install.MODEL_KEY_ENV}=fixture-key\n"
    )
    assert install.resume_model_key(None) == "fixture-key"
    assert path.read_text() == "fixture-key\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_dispatch_retries_from_committed_bundle_when_ca_is_empty(guest, monkeypatch):
    pem, cert = guest / "hermes.pem", guest / "hermes.crt"
    public = "-----BEGIN CERTIFICATE-----\nfixture\n-----END CERTIFICATE-----\n"
    settings.atomic_text(pem, public + "fixture-private-key\n")
    cert.touch()
    run = Mock()
    monkeypatch.setattr(install, "run", run)

    prepare_dispatch_tls(pem, cert)

    run.assert_not_called()
    assert cert.read_text() == public
    assert stat.S_IMODE(pem.stat().st_mode) == 0o600
