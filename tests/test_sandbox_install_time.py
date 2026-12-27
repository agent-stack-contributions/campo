"""Check install timing and recovery without starting a VM."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from control_plane.sandbox import (
    cache,
    capacity,
    cli,
    compute,
    experiments,
    guest_network,
    hermes_dashboard,
    install,
    install_inventory,
    install_time,
    instance,
    packages,
    services,
    staffing,
    team,
    vault,
    vm,
    worker_limits,
    worker_runtime,
    zone_placement,
)


def test_install_waits_scale(monkeypatch):
    monkeypatch.delenv(install_time.ENV, raising=False)
    default = install_time.current()
    assert (default.total, default.service, default.plugin) == (1800, 900, 120)
    assert (default.hermes, default.dashboard, default.capacity, default.settle) == (
        180,
        180,
        300,
        420,
    )
    monkeypatch.setenv(install_time.ENV, "3600")
    slow = install_time.current()
    assert (slow.total, slow.service, slow.plugin) == (3600, 1800, 240)
    assert (slow.hermes, slow.dashboard, slow.capacity, slow.settle) == (
        360,
        360,
        480,
        720,
    )
    assert install_time.Waits(300).settle == 180


@pytest.mark.parametrize("value", ["299", "7201", "30m", "-1", "1.5"])
def test_apply_rejects_bad_install_timeout(value, monkeypatch, capsys):
    argv = ["campo", "sandbox", "apply", "work", "work.yml", "--install-timeout", value]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
    assert "300 to 7200 seconds" in capsys.readouterr().err


def test_apply_accepts_install_timeout(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        ["campo", "sandbox", "apply", "work", "work.yml", "--install-timeout", "3600"],
    )
    operate = Mock()
    monkeypatch.setattr(cli, "operate", operate)
    cli.main()
    assert operate.call_args.args[1].install_timeout == 3600


def test_forgejo_wait_polls_for_the_bundled_plugin(monkeypatch):
    monkeypatch.setenv(install_time.ENV, "3600")
    api = Mock()
    api.call.side_effect = [
        [{"pluginKey": "other"}],
        [{"pluginKey": "campo.forgejo-agent-access"}],
    ]
    wait = Mock(wraps=services.wait)
    monkeypatch.setattr(services, "wait", wait)
    monkeypatch.setattr(time, "sleep", Mock())
    services.wait_for_forgejo_plugin(api)
    assert wait.call_args.kwargs["timeout"] == 240
    assert api.call.call_args_list == [call("/api/plugins?status=ready")] * 2


def test_first_apply_uses_fresh_docker_login(tmp_path, monkeypatch):
    lab = vm.SandboxVM("limactl", tmp_path, "campo-work")
    lab.install_waits = install_time.Waits(3600)
    run = Mock(side_effect=[b"", b"ubuntu sudo", b"", b"", b""])
    monkeypatch.setattr(lab, "run", run)
    monkeypatch.setattr(
        vm, "shutdown_for_snapshot", lambda _lab: lab.guest("docker", "ps")
    )
    lab.finish_guest_boot()
    lab.guest("docker", "info")
    assert run.call_args_list[0].args[-3:] == ("cloud-init", "status", "--wait")
    assert run.call_args_list[0].kwargs["timeout"] == 3600
    assert run.call_args_list[2].args[-4:] == ("sg", "docker", "-c", "exec docker ps")
    assert run.call_args_list[3] == call(
        "start", "--tty=false", "--timeout=3600s", "campo-work", timeout=3630
    )
    assert run.call_args_list[4].args[-2:] == ("docker", "info")
    assert "sg" not in run.call_args_list[4].args


def test_retry_keeps_login_with_docker_group(tmp_path, monkeypatch):
    lab = vm.SandboxVM("limactl", tmp_path, "campo-work")
    guest = Mock(side_effect=[b"", b"ubuntu docker"])
    shutdown = Mock()
    monkeypatch.setattr(lab, "guest", guest)
    monkeypatch.setattr(vm, "shutdown_for_snapshot", shutdown)
    lab.finish_guest_boot()
    shutdown.assert_not_called()


def test_partial_install_restores_saved_egress_before_model_check(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    monkeypatch.setattr(os, "umask", Mock())
    (tmp_path / "installed").touch()
    (tmp_path / install.INTERNET_MARKER).touch()
    operations = Mock()
    monkeypatch.setattr(install, "rewrite_firewall", operations.firewall)
    monkeypatch.setattr(install, "verify_installed_model", operations.model)
    install.main({}, image=None)
    assert operations.mock_calls == [call.firewall(tmp_path), call.model(None, None)]


@pytest.mark.parametrize("policy", [install.INTERNET, guest_network.SPLIT])
def test_first_install_closes_the_vm_after_hermes_is_downloaded(
    tmp_path, monkeypatch, policy
):
    """Closing it earlier broke every fresh install with `internet_access: true`."""
    order = Mock()
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    monkeypatch.setattr(install, "network_policy", lambda _private: policy)
    monkeypatch.setattr(install, "rewrite_firewall", order.close_vm)
    monkeypatch.setattr(install, "play", order.download_services)
    monkeypatch.setattr(install, "start_hermes", order.download_hermes)
    inventory = {
        "stack_components": {"paperclip": {}, "forgejo": {}, "zulip": {"hostname": "z"}}
    }
    monkeypatch.setattr(install, "config", lambda *_args, **_kwargs: inventory)
    for name in (
        "ensure_loopback_name",
        "owner_setup",
        "prepare_dispatch",
        "prepare_files",
        "prepare_guest",
        "prepare_team",
        "stage_paperclip_cli",
    ):
        monkeypatch.setattr(install, name, Mock())
    monkeypatch.setattr(install_inventory, "endpoints", Mock())
    for name in ("managed_hermes", "prepare_paperclip", "verify_prepared_hermes"):
        monkeypatch.setattr(cache, name, Mock())
    for module in (compute, experiments):
        monkeypatch.setattr(module, "render_for_install", Mock())
    monkeypatch.setattr(packages, "configure", Mock())
    monkeypatch.setattr(vault, "file_kinds", Mock())
    monkeypatch.setattr(vault, "set_staging_inventory", Mock())
    monkeypatch.setattr(vault, "worker_paths", Mock())
    monkeypatch.setattr(worker_limits, "reconcile", Mock())
    install.first_install({"paperclip": 3100}, {"name": "m", "port": 1}, None, {}, None)
    assert [entry[0] for entry in order.mock_calls] == [
        "download_services",
        "download_hermes",
        "close_vm",
    ]


def test_guest_call_passes_install_timeout_env_and_limit(tmp_path, monkeypatch):
    box = instance.Sandbox("limactl", tmp_path, "work")
    box.install_waits = install_time.Waits(3600)
    guest = Mock(return_value=b"")
    monkeypatch.setattr(box, "guest", guest)
    box.manage(
        {"revision": "a" * 40, "ports": {"paperclip": 3100}, "vm": {"base": ""}},
        "install",
    )
    argv = guest.call_args.args
    assert argv[:2] == ("env", "CAMPO_INSTALL_TIMEOUT=3600")
    assert guest.call_args.kwargs["timeout"] == 3630


def test_capacity_unit_and_deploy_use_install_timeout_env(tmp_path, monkeypatch):
    monkeypatch.setenv(install_time.ENV, "3600")
    run = Mock()
    monkeypatch.setattr(install, "run", run)
    capacity.enable(tmp_path / "root", tmp_path / "private", tmp_path / "state")
    service_call = next(
        entry
        for entry in run.call_args_list
        if entry.args[-1].endswith("campo-hermes-capacity@.service")
    )
    assert "Environment=CAMPO_INSTALL_TIMEOUT=3600\n" in service_call.kwargs["data"]

    private = tmp_path / "private"
    state = tmp_path / "state"
    (private / "team").mkdir(parents=True)
    (state / "paperclip").mkdir(parents=True)
    (state / "paperclip" / "site.compose.yaml").write_text("{}")
    (private / "paperclip.compose.json").write_text(json.dumps({"services": {}}))
    monkeypatch.setattr(install, "read_inventory", lambda _path: {})
    monkeypatch.setattr(vault, "worker_paths", lambda _state, _inv: [])
    monkeypatch.setattr(
        team,
        "register_services",
        lambda *_args, **_kwargs: ("worker-1010", "dashboard-1010"),
    )
    monkeypatch.setattr(packages, "update_overlay", Mock())
    sub = Mock()
    monkeypatch.setattr(subprocess, "run", sub)
    worker_runtime.mark(private, 1010, stopped=True)
    capacity.deploy(private, state, tmp_path / "source", (1010, 18810, 19110))
    assert not worker_runtime.parked(private)
    store_call, up_call = sub.call_args_list
    assert store_call.kwargs["timeout"] == 60
    args = up_call.args[0]
    assert args[args.index("--wait-timeout") + 1] == "360"
    assert up_call.kwargs["timeout"] == 390


def test_team_compose_and_staffing_settle_align_capacity_timeouts(
    tmp_path, monkeypatch
):
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "paperclip.env").write_text("")
    monkeypatch.delenv(install_time.ENV, raising=False)
    overlay = team.compose(root, tmp_path, "fixture/hermes:local", tmp_path / "bridge")
    env = overlay["services"]["server"]["environment"]
    assert env["PAPERCLIP_HERMES_CAPACITY_TIMEOUT_MS"] == "300000"

    monkeypatch.setenv(install_time.ENV, "3600")
    slow = team.compose(root, tmp_path, "fixture/hermes:local", tmp_path / "bridge")
    assert (
        slow["services"]["server"]["environment"][
            "PAPERCLIP_HERMES_CAPACITY_TIMEOUT_MS"
        ]
        == "480000"
    )

    api = Mock()
    api.object.return_value = {
        "id": "agent-1",
        "lifecycleState": "ready",
        "adapterConfig": {
            "expectedProfile": "paperclip-agent-1",
            "apiBaseUrl": "http://127.0.0.1:18642/p/paperclip-agent-1",
        },
    }
    api.call.return_value = []
    wait_spy = Mock(wraps=lambda *args, **kwargs: api.object(""))
    monkeypatch.setattr(staffing, "wait", wait_spy)
    team_dir = tmp_path / "team"
    team_dir.mkdir(exist_ok=True)
    (team_dir / team.POLICY).write_text(
        json.dumps(
            {
                "slots": [
                    {
                        "port": 18642,
                        "adminUrl": "http://127.0.0.1:18643",
                        "adminTokenFile": "/secret",
                    }
                ]
            }
        )
    )
    api.call.side_effect = [[], {"id": "k1", "token": "tok"}]
    monkeypatch.setattr(zone_placement, "place_slot", Mock())
    monkeypatch.setattr(hermes_dashboard, "put_soul", Mock())
    monkeypatch.setattr(hermes_dashboard, "put_env", Mock())
    monkeypatch.setattr(staffing, "_push_profile_settings", Mock())
    staffing.settle(
        api,
        team_dir,
        {"id": "agent-1"},
        {"identity": "ada", "name": "Ada"},
    )
    assert wait_spy.call_args.kwargs["timeout"] == 720

    patch = (
        Path(__file__).resolve().parents[1]
        / "components/orchestration/paperclip/image/paperclip-managed-profile.patch"
    ).read_text()
    assert "PAPERCLIP_HERMES_CAPACITY_TIMEOUT_MS" in patch
    lifecycle_section = patch.split(
        "+++ b/server/src/services/hermes-gateway-lifecycle.ts"
    )[1].split("diff --git ")[0]
    tx_body = lifecycle_section.split("async function tryReserveExistingSlot")[1].split(
        "async function reserveConnection"
    )[0]
    assert "addRuntime(" not in tx_body
    assert "async function reserveConnection" in lifecycle_section


def test_paperclip_reserve_connection_retries_and_errors(tmp_path):
    patch = (
        Path(__file__).resolve().parents[1]
        / "components/orchestration/paperclip/image/paperclip-managed-profile.patch"
    ).read_text()
    section = patch.split("+++ b/server/src/services/hermes-gateway-lifecycle.ts")[
        1
    ].split("diff --git ")[0]
    source_ts = "\n".join(
        line[1:] for line in section.splitlines()[1:] if line.startswith("+")
    )
    probe_mjs = tmp_path / "probe.mjs"
    probe_mjs.write_text(
        """
import assert from "node:assert/strict";
import { stripTypeScriptTypes } from "node:module";

const ts = process.env.LIFECYCLE_TS;
const js = stripTypeScriptTypes(ts, { mode: "transform" });
const timeoutSlice = js.slice(
  js.indexOf("const DEFAULT_CAPACITY_TIMEOUT_MS"),
  js.indexOf("function addRuntime"),
);
const capacityTimeoutMs = new Function(
  "process",
  timeoutSlice + "; return capacityTimeoutMs;",
);
assert.equal(capacityTimeoutMs({ env: {} })(), 300000);
assert.equal(
  capacityTimeoutMs({ env: { PAPERCLIP_HERMES_CAPACITY_TIMEOUT_MS: "480000" } })(),
  480000,
);
for (const bad of ["1000", "9999999", "abc"]) {
  assert.equal(
    capacityTimeoutMs({ env: { PAPERCLIP_HERMES_CAPACITY_TIMEOUT_MS: bad } })(),
    300000,
  );
}

const reserveSlice = js.slice(
  js.indexOf("const MAX_CAPACITY_GROWTH_ATTEMPTS"),
  js.indexOf("async function storeBinding"),
);
const makeReserve = (outcomes, calls) => new Function(
  "tryReserveExistingSlot",
  "addRuntime",
  "process",
  reserveSlice + "; return reserveConnection;",
)(
  async () => outcomes.shift(),
  async (_sock, count) => { calls.push(count); },
  { env: { PAPERCLIP_HERMES_CAPACITY_SOCKET: "/tmp/cap.sock" } },
);

const retryCalls = [];
const ok = await makeReserve(
  [{ status: "grow", count: 2 }, { status: "grow", count: 3 }, { status: "reserved" }],
  retryCalls,
)({}, {}, "https://h");
assert.equal(ok, true);
assert.deepEqual(retryCalls, [2, 3]);

const flatCalls = [];
await assert.rejects(
  makeReserve(
    [{ status: "grow", count: 2 }, { status: "grow", count: 2 }],
    flatCalls,
  )({}, {}, "https://h"),
  /No managed Hermes gateway port is available/,
);
assert.deepEqual(flatCalls, [2]);

const boundedCalls = [];
await assert.rejects(
  makeReserve(
    [2, 3, 4, 5, 6].map((count) => ({ status: "grow", count })),
    boundedCalls,
  )({}, {}, "https://h"),
  /No managed Hermes gateway port is available/,
);
assert.deepEqual(boundedCalls, [2, 3, 4, 5]);

const lostCalls = [];
const lost = await makeReserve([{ status: "lost" }], lostCalls)({}, {}, "https://h");
assert.equal(lost, false);
assert.deepEqual(lostCalls, []);
"""
    )
    node = shutil.which("node")
    assert node, "node binary required on PATH"
    subprocess.run(  # noqa: S603 -- runs local unit probe against patched TypeScript slice
        [node, str(probe_mjs)],
        env={**os.environ, "LIFECYCLE_TS": source_ts},
        check=True,
        timeout=20,
    )


@pytest.mark.parametrize(
    ("returncode", "report", "should_pass"),
    [
        (
            2,
            {
                "status": "done",
                "errors": [],
                "recoverable_errors": {"DEPRECATED": ["users.0.uid"]},
            },
            True,
        ),
        (
            2,
            {
                "status": "done",
                "errors": ["docker failed"],
                "recoverable_errors": {"DEPRECATED": []},
            },
            False,
        ),
        (
            2,
            {
                "status": "done",
                "errors": [],
                "recoverable_errors": {"OTHER": ["something failed"]},
            },
            False,
        ),
        (
            2,
            {
                "status": "running",
                "errors": [],
                "recoverable_errors": {"DEPRECATED": ["users.0.uid"]},
            },
            False,
        ),
        (1, None, False),
    ],
)
def test_finish_guest_boot_cloud_init_exit_codes(
    tmp_path, monkeypatch, returncode, report, should_pass
):
    lab = vm.SandboxVM("lima", tmp_path, "campo-test")
    calls = []

    def fake_guest(*args, **kwargs):
        calls.append(args)
        if args[:3] == ("cloud-init", "status", "--wait"):
            raise subprocess.CalledProcessError(returncode, args)
        if args[:2] == ("sh", "-c"):
            return json.dumps(report).encode()
        return b"docker"

    monkeypatch.setattr(lab, "guest", fake_guest)
    if should_pass:
        lab.finish_guest_boot()
        assert len(calls) == 3
    else:
        with pytest.raises(subprocess.CalledProcessError):
            lab.finish_guest_boot()
        assert len(calls) == (1 if returncode == 1 else 2)
