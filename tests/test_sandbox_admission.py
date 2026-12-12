"""Check sandbox ownership and recovery before the first policy write."""

import os
import stat

import pytest

from control_plane.sandbox import actions, approvals, delivery, install
from control_plane.sandbox import guest as guest_manager

INSTALL = {
    "prepared": False,
    "instance_id": "new-instance",
    "ports": {},
    "internet_access": True,
    "agent_approvals": "smart",
    "actions": {"repositories": ["project"]},
}


@pytest.fixture
def guest_request(guest, monkeypatch):
    # guest.main sets the process umask; isolate it from the rest of the suite.
    old_mask = os.umask(0o077)
    monkeypatch.setattr(guest_manager, "verify", lambda *_: None)
    monkeypatch.setattr(guest_manager, "inventory", dict)
    monkeypatch.setattr(delivery, "apply_guest", lambda *_: None)
    try:
        yield guest
    finally:
        os.umask(old_mask)


@pytest.mark.parametrize(
    "partial", ["fresh", "empty-directory", "policy-files", "owned"]
)
def test_install_claims_guest_before_writing_policies(
    guest_request, monkeypatch, partial
):
    marker = guest_request / "instance-id"
    commands: list[tuple[str, ...]] = []

    def docker(*argv, **_kwargs):
        commands.append(argv)
        return ""

    monkeypatch.setattr(install, "run", docker)
    if partial != "fresh":
        install.PRIVATE.mkdir(mode=0o700)
    if partial == "empty-directory":
        install.PRIVATE.chmod(0o755)
    if partial == "policy-files":
        for name in (
            actions.FILE,
            approvals.FILE,
            install.INTERNET_MARKER,
            install.OFFLINE_MARKER,
        ):
            (install.PRIVATE / name).touch()
    if partial == "owned":
        marker.write_text("new-instance\n")
        install.STATE.mkdir()
        (install.PRIVATE / "credentials.txt").write_text("existing setup data")

    save_policies = guest_manager.save_policies

    def save(request):
        assert marker.read_text() == "new-instance\n"
        assert stat.S_IMODE(install.PRIVATE.stat().st_mode) == 0o700
        save_policies(request)

    deployed = []

    def deploy(*_args, image):
        assert image is None
        assert approvals.mode(install.PRIVATE) == "smart"
        assert actions.opted_in(install.PRIVATE, "project")
        assert (install.PRIVATE / install.INTERNET_MARKER).is_file()
        deployed.append(True)

    monkeypatch.setattr(guest_manager, "save_policies", save)
    monkeypatch.setattr(install, "main", deploy)
    guest_manager.main("install", INSTALL)
    assert deployed == [True]
    if partial in {"empty-directory", "policy-files"}:
        assert commands == [("docker", "ps", "-aq"), ("docker", "volume", "ls", "-q")]
    else:
        assert not commands


@pytest.mark.parametrize(
    ("conflict", "message"),
    [
        ("foreign-owner", "already contains a Campo sandbox"),
        ("installed", "already contains a Campo sandbox"),
        ("state", "unfinished Campo setup"),
        ("unknown-file", "unfinished Campo setup"),
        ("policy-link", "unfinished Campo setup"),
        ("container", "unfinished Campo setup"),
        ("volume", "unfinished Campo setup"),
    ],
)
def test_install_refuses_other_disks_before_policy_writes(
    guest_request, monkeypatch, conflict, message
):
    marker = guest_request / "instance-id"
    install.PRIVATE.mkdir()
    if conflict == "foreign-owner":
        marker.write_text("other-instance\n")
    elif conflict == "installed":
        (install.PRIVATE / "installed").touch()
    elif conflict == "state":
        install.STATE.mkdir()
    elif conflict == "unknown-file":
        (install.PRIVATE / "credentials.txt").touch()
    elif conflict == "policy-link":
        (install.PRIVATE / install.INTERNET_MARKER).symlink_to(
            guest_request / "missing"
        )

    before = set(install.PRIVATE.iterdir())
    old_marker = marker.read_text() if marker.is_file() else None
    engine_data = {"container": "ps", "volume": "volume"}.get(conflict)
    monkeypatch.setattr(
        install,
        "run",
        lambda *argv, **_: "old-object" if argv[1] == engine_data else "",
    )
    with pytest.raises(RuntimeError, match=message):
        guest_manager.main("install", INSTALL)
    assert set(install.PRIVATE.iterdir()) == before
    assert (marker.read_text() if marker.is_file() else None) == old_marker


def test_builder_cannot_adopt_an_empty_private_directory(guest):
    install.PRIVATE.mkdir()
    with pytest.raises(RuntimeError, match="unfinished Campo setup"):
        install.require_empty_disk(prepared=True)
    assert not (guest / "instance-id").exists()


@pytest.mark.parametrize("mode", ["upgrade", "model", "vault"])
def test_policy_updates_require_a_completed_install(guest_request, mode):
    install.PRIVATE.mkdir()
    with pytest.raises(RuntimeError, match="Setup is incomplete"):
        guest_manager.main(mode, INSTALL)
    assert not list(install.PRIVATE.iterdir())
