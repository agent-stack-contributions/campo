"""Check credential restoration and old snapshot cleanup during upgrades."""

import json
from subprocess import CalledProcessError
from unittest.mock import Mock

import pytest

from control_plane.sandbox import (
    cache,
    cli,
    diagnostics,
    install,
    lead_access,
    lifecycle,
    paperclip_cli,
    repository_access,
    settings,
    team,
    tidy,
    upgrade,
    vault,
)
from control_plane.sandbox import guest as guest_ops

TAG = "campo-" + "c" * 32
OLD = "a" * 40
NEW = "b" * 40
ENDPOINT = "http://127.0.0.1:3300"


@pytest.mark.parametrize("admitted", [True, False])
def test_upgrade_reenrolls_after_deploy_only_for_admitted_repo(
    guest, monkeypatch, admitted
):
    private = guest / "private"
    directory = private / "team"
    directory.mkdir(parents=True)
    settings.atomic_json(directory / team.POLICY, {})
    if admitted:
        settings.atomic_json(
            directory / repository_access.FILE,
            {"version": 2, "primaryRepository": "demo"},
        )
    settings.atomic_json(
        private / "hermes.compose.json", {"services": {install.PROFILE: {}}}
    )
    tools = guest / "inputs"
    tools.mkdir()
    (tools / "manifest.json").write_text(
        json.dumps(
            {
                "images": [],
                "paperclip_image": "paperclip",
                "hermes_image": "hermes",
                "managed_hermes_image": "worker",
            }
        )
    )
    for component in ("paperclip", "zulip"):
        (install.STATE / component / "upstream").mkdir(parents=True)
    inventory = {
        "stack_components": {
            "paperclip": {},
            "zulip": {},
            "forgejo": {"endpoint": ENDPOINT},
            "hermes": {"roles": [{"configuration": {}}]},
        }
    }
    monkeypatch.setattr(
        cache, "manifests", lambda _python: ({}, "proxy@sha256:" + "a" * 64)
    )
    monkeypatch.setattr(guest_ops, "inventory", lambda: inventory)
    monkeypatch.setattr(guest_ops, "change_team_model", Mock(return_value=False))
    monkeypatch.setattr(
        guest_ops, "model_request", lambda request: (request["model"], None)
    )
    for obj, names in (
        (guest_ops, ("apply_model", "configure_packages", "finish_team_upgrade")),
        (paperclip_cli, ("stage", "register_skill")),
        (vault, ("set_requested_inventory", "worker_paths")),
        (install, ("prepare_dispatch", "prepare_team")),
    ):
        for name in names:
            monkeypatch.setattr(obj, name, Mock())
    steps = Mock()

    def deploy(variables, recipe, *, tools, inventory):
        assert recipe == "deploy"
        install.save_inventory(variables, inventory)
        saved = install.read_inventory(inventory)
        assert list(saved["stack_components"]) == [
            "zulip",
            "paperclip",
            "forgejo",
            "hermes",
        ]

    steps.deploy.side_effect = deploy
    monkeypatch.setattr(install, "play", steps.deploy)
    monkeypatch.setattr(lead_access, "enroll", steps.enroll)
    monkeypatch.setattr(guest_ops, "verify", steps.verify)

    guest_ops.stage_upgrade({"model": {"name": "existing-model"}})

    assert [call[0] for call in steps.mock_calls] == (
        ["deploy", "enroll", "verify"] if admitted else ["deploy", "verify"]
    )
    if admitted:
        args = steps.enroll.call_args.args
        assert (args[0], args[1].origin, args[2]) == (directory, ENDPOINT, "demo")


@pytest.mark.parametrize(
    ("message", "missing"),
    [
        (f'"snapshot tag \\"{TAG}\\" not found"', True),
        (f'snapshot tag "{TAG}" not found', True),
        (f"snapshot tag {TAG} not found", True),
        (f"snapshot tag campo-{'d' * 32} not found", False),
        ("permission denied", False),
    ],
)
def test_upgrade_only_ignores_missing_old_snapshot(
    tmp_path, monkeypatch, message, missing
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    lab = cli.Sandbox("unused-lima", tmp_path, "campo-test")
    monkeypatch.setattr(
        "control_plane.sandbox.update_idle.probe", lambda *_args, **_kwargs: None
    )
    settings.atomic_json(lab.state, {"revision": OLD, "recovery_snapshot": TAG})
    proposal = tmp_path / "target.yaml"
    proposal.write_text(f'revision: "{NEW}"\n')
    for name in ("validate_revision", "urls"):
        monkeypatch.setattr(lab, name, Mock())
    monkeypatch.setattr(lifecycle, "shutdown_for_snapshot", Mock())
    monkeypatch.setattr(upgrade, "inputs", Mock(return_value=None))
    monkeypatch.setattr(tidy, "after_apply", Mock())
    activate = Mock()
    monkeypatch.setattr(lifecycle, "activate", activate)

    def run(*args, capture_stderr=False):
        if args[:2] == ("snapshot", "delete"):
            assert args == ("snapshot", "delete", lab.name, "--tag", TAG)
            assert capture_stderr
            raise CalledProcessError(
                1, args, stderr=f"time=now level=fatal msg={message}\n".encode()
            )

    monkeypatch.setattr(lab, "run", run)
    if missing:
        lifecycle.apply(lab, proposal)
        activate.assert_called_once()
        assert lab.read()["revision"] == NEW
        assert lab.read()["recovery_snapshot"] != TAG
        assert not lab.pending.exists()
    else:
        monkeypatch.setattr(
            diagnostics, "collect", Mock(return_value=tmp_path / "evidence")
        )
        with pytest.raises(RuntimeError, match="left in place") as failure:
            lifecycle.apply(lab, proposal, keep_failed=True)
        assert message in str(failure.value.__cause__)
        activate.assert_not_called()
        assert lab.read()["revision"] == OLD
