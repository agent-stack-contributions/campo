"""Check that `up` brings the Runner VM back after a reboot, and `status` says it's off."""

import gzip
import json
import lzma
import os
import subprocess
import sys

import pytest

from control_plane.sandbox import runner_memory, runner_vm, testenv
from tests.test_runner_memory import BASE_ID, CONFIG, NEW_ID, OLD_ID, fixture_world

__all__ = ["fixture_world"]

# The `world` fixture replaces this with a stub; the damaged-record tests need the real one.
SERVICE_STATE = testenv.service_state
OFFLINE = "Runner VM: offline, so pull requests wait for checks."


@pytest.fixture(name="rebooted")
def fixture_rebooted(world, monkeypatch):
    """A created Runner VM whose transient unit is gone, as after a host reboot."""
    lab, args, events = world
    save_config(lab, CONFIG)
    runner_memory.dispatch(lab, args)
    events.clear()
    monkeypatch.setattr(testenv, "service_state", lambda *_a: "inactive")
    monkeypatch.setattr(lab, "instance_status", lambda: "Stopped")
    for step in ("boot", "resume", "check_ready", "publish_access"):
        monkeypatch.setattr(lab, step, lambda *_a, step=step: events.append(step))
    monkeypatch.setattr(lab, "urls", lambda: events.append("urls"))
    return lab, args, events


SANDBOX_UP = ["boot", "resume", "check_ready", "publish_access", "urls"]


def save_config(lab, config):
    lab.state.write_text(
        json.dumps(
            {"instance_id": "abc", "revision": "abc123", "ports": {"zulip": 1}} | config
        )
    )


def test_up_creates_the_stopped_runner_after_the_ready_check(rebooted, capsys):
    lab, _args, events = rebooted
    lab.up()
    assert events == [*SANDBOX_UP, ("create", OLD_ID)]
    assert "Warning" not in capsys.readouterr().err


def test_up_creates_the_offline_runner_when_the_sandbox_is_already_running(
    rebooted, monkeypatch, capsys
):
    lab, _args, events = rebooted
    monkeypatch.setattr(lab, "instance_status", lambda: "Running")
    lab.up()
    assert events == [*SANDBOX_UP, ("create", OLD_ID)]
    assert "Warning" not in capsys.readouterr().err


def test_up_creates_no_runner_when_the_sandbox_is_not_ready(rebooted, monkeypatch):
    lab, _args, events = rebooted

    def unready(_config):
        raise RuntimeError("Host endpoint unavailable")

    monkeypatch.setattr(lab, "check_ready", unready)
    with pytest.raises(RuntimeError, match="Host endpoint unavailable"):
        lab.up()
    assert events == ["boot", "resume"]


def test_up_leaves_an_online_runner_alone(rebooted, monkeypatch, capsys):
    lab, _args, events = rebooted
    monkeypatch.setattr(testenv, "service_state", lambda *_a: "active")
    # Even with nothing saved, a running VM needs no action.
    runner_memory.path(lab).unlink()
    lab.up()
    assert events == SANDBOX_UP
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("vm_left", [True, False])
def test_up_without_saved_inputs_says_what_to_run(rebooted, capsys, vm_left):
    lab, _args, events = rebooted
    runner_memory.path(lab).unlink()
    if not vm_left:
        target = runner_vm.directory(lab)
        (target / "environment.json").unlink()
        target.rmdir()
    lab.up()
    said = capsys.readouterr().err
    assert "No Runner inputs are saved for this sandbox." in said
    assert (
        "./campo sandbox runner create test REPOSITORY DISK --runner-binary FILE "
        "--images FILE --check-image-id ID --base-image-id ID" in said
    )
    assert events == SANDBOX_UP


def assert_kept(rebooted, capsys, problem):
    """`up` succeeds, changes nothing and prints the reason and the command."""
    lab, _args, events = rebooted
    saved = runner_memory.path(lab).read_text()
    lab.up()
    said = capsys.readouterr().err
    assert problem in said
    assert f"Fix that, then run {runner_memory.create_command(lab)}" in said
    assert f"--base-image-id {BASE_ID}" in said
    assert events == SANDBOX_UP
    assert runner_memory.path(lab).read_text() == saved
    assert lab.read()["actions"] == CONFIG["actions"]
    assert runner_vm.exists(lab)


@pytest.mark.parametrize("field", runner_memory.FILES)
def test_up_reports_a_missing_input_file(rebooted, capsys, field):
    getattr(rebooted[1], field).unlink()
    assert_kept(rebooted, capsys, f"The remembered {field} is missing")


def test_up_reports_an_archive_without_the_pinned_image(rebooted, capsys):
    runner_vm.CHECK_PIN.write_text(f"check_image:\n  image_id: {NEW_ID}\n")
    assert_kept(rebooted, capsys, f"must hold {NEW_ID} under exactly one name:tag")


def cut_gzip(data):
    return gzip.compress(data)[:9]


def cut_gzip_body(data):
    return gzip.compress(data, compresslevel=0)[:1100]


def damaged_gzip(data):
    # An invalid block type right after the ten-byte header.
    return gzip.compress(data)[:10] + b"\xff" * 64


def cut_xz(data):
    return lzma.compress(data)[:40]


@pytest.mark.parametrize("damage", [cut_gzip, cut_gzip_body, damaged_gzip, cut_xz])
def test_up_reports_a_damaged_compressed_archive(rebooted, capsys, damage):
    images = rebooted[1].images
    images.write_bytes(damage(images.read_bytes()))
    damaged = images.read_bytes()
    record = runner_vm.directory(rebooted[0]) / "environment.json"
    before = record.read_text()
    assert_kept(rebooted, capsys, "couldn't bring the Runner VM back")
    assert images.read_bytes() == damaged
    assert record.read_text() == before


def test_a_cut_archive_is_named_in_the_error(tmp_path):
    images = tmp_path / "images.tar.gz"
    images.write_bytes(cut_gzip(bytes(1024)))
    with pytest.raises(ValueError, match=r"images\.tar\.gz is incomplete or damaged"):
        runner_vm.image_tags(images, {})


def test_up_reports_a_failed_create_and_the_next_up_tries_again(
    rebooted, monkeypatch, capsys
):
    create = runner_vm.create

    def fail(*_args):
        raise RuntimeError("The Runner VM did not come online.")

    monkeypatch.setattr(runner_vm, "create", fail)
    assert_kept(rebooted, capsys, "The Runner VM did not come online.")
    monkeypatch.setattr(runner_vm, "create", create)
    lab, _args, events = rebooted
    monkeypatch.setattr(lab, "instance_status", lambda: "Running")
    events.clear()
    lab.up()
    assert events == [*SANDBOX_UP, ("create", OLD_ID)]


def test_up_replaces_nothing_when_systemd_cannot_answer(rebooted, monkeypatch, capsys):
    def fail(*_args):
        raise subprocess.CalledProcessError(1, "systemctl")

    monkeypatch.setattr(testenv, "service_state", fail)
    assert_kept(rebooted, capsys, "systemctl")


@pytest.fixture(name="systemctl")
def fixture_systemctl(rebooted, monkeypatch):
    """The real unit lookup, recording each systemctl call instead of running it."""
    calls: list[tuple[str, ...]] = []

    def run(_directory, *args, **_kwargs):
        calls.append(args)
        return "inactive\n"

    monkeypatch.setattr(testenv, "service_state", SERVICE_STATE)
    monkeypatch.setattr(testenv, "run", run)
    return runner_vm.directory(rebooted[0]) / "environment.json", calls


DAMAGED = [
    "{",
    "null",
    "[]",
    '"text"',
    "{}",
    '{"id": null}',
    '{"id": 7}',
    '{"id": ["a"]}',
    '{"id": "../x"}',
    json.dumps({"id": "a" * 32, "role": None}),
    json.dumps({"id": "a" * 32, "role": ["runner"]}),
    # Valid for a test VM, but a Runner lookup must not ask about a test unit.
    json.dumps({"id": "a" * 32}),
    json.dumps({"id": "a" * 32, "role": "test"}),
]


@pytest.mark.parametrize("record", DAMAGED)
def test_a_damaged_record_leaves_the_vm_alone(rebooted, systemctl, capsys, record):
    lab, _args, _events = rebooted
    path, calls = systemctl
    path.write_text(record)
    assert_kept(rebooted, capsys, "couldn't bring the Runner VM back")
    lab.status()
    lines = [x for x in capsys.readouterr().out.splitlines() if "Runner" in x]
    assert len(lines) == 1
    assert lines[0].startswith("Runner VM: could not read its state (")
    assert path.read_text() == record
    assert calls == []


def test_a_valid_record_asks_systemd_for_its_own_unit(rebooted, systemctl):
    lab, _args, events = rebooted
    path, calls = systemctl
    path.write_text(json.dumps({"id": "a" * 32, "role": "runner"}))
    lab.up()
    assert {call[-1] for call in calls} == {f"campo-runner-{'a' * 32}.service"}
    assert events == [*SANDBOX_UP, ("create", OLD_ID)]


@pytest.mark.parametrize("role", [{}, {"role": "test"}])
def test_a_test_vm_record_may_leave_out_its_role(tmp_path, role):
    directory = tmp_path / "campo-test.abc.tests" / "one"
    directory.mkdir(parents=True)
    record = {"id": "a" * 32} | role
    (directory / "environment.json").write_text(json.dumps(record))
    assert testenv.unit(directory) == f"campo-test-{'a' * 32}.service"


@pytest.mark.parametrize("role", [{}, {"role": "test"}])
def test_remove_keeps_a_runner_whose_unit_is_unknown(rebooted, systemctl, role):
    path, calls = systemctl
    path.write_text(json.dumps({"id": "a" * 32} | role))
    with pytest.raises(ValueError, match="no valid service identity"):
        testenv.remove(runner_vm.directory(rebooted[0]))
    assert path.is_file()
    assert calls == []


def test_up_reports_inputs_for_a_repository_that_left_actions(rebooted, capsys):
    lab, _args, events = rebooted
    save_config(lab, {"actions": {"repositories": ["other"]}})
    lab.up()
    assert "The saved Runner inputs are for demo" in capsys.readouterr().err
    assert events == SANDBOX_UP


def test_a_closed_output_pipe_does_not_stop_the_runner(rebooted):
    lab, _args, events = rebooted
    reader, writer = os.pipe()
    os.close(reader)
    closed = os.fdopen(writer, "w")
    saved = sys.stdout, sys.stderr
    sys.stdout = sys.stderr = closed
    try:
        lab.up()
    finally:
        sys.stdout, sys.stderr = saved
        try:
            closed.close()
        except BrokenPipeError:
            pass
    assert events[-1] == ("create", OLD_ID)


def test_status_shows_one_line_for_an_offline_runner(rebooted, capsys):
    lab, _args, _events = rebooted
    lab.status()
    lines = [x for x in capsys.readouterr().out.splitlines() if "Runner" in x]
    assert lines == [f"{OFFLINE} Run ./campo sandbox up test"]


def test_status_says_to_finish_an_apply_first(rebooted, capsys):
    lab, _args, _events = rebooted
    lab.pending.write_text(json.dumps({"mode": "upgrade", "target": {}}))
    lab.status()
    assert f"{OFFLINE} Finish the apply or run recover first." in (
        capsys.readouterr().out
    )


def test_status_survives_a_missing_systemctl(rebooted, monkeypatch, capsys):
    def missing(*_args):
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(testenv, "service_state", missing)
    rebooted[0].status()
    assert "Runner VM: could not read its state (systemctl)." in capsys.readouterr().out


def test_status_is_quiet_for_an_online_runner(rebooted, monkeypatch, capsys):
    monkeypatch.setattr(testenv, "service_state", lambda *_a: "active")
    rebooted[0].status()
    assert "Runner" not in capsys.readouterr().out


def test_a_sandbox_without_actions_prints_nothing_new(rebooted, capsys):
    lab, _args, events = rebooted
    save_config(lab, {})
    lab.up()
    lab.status()
    said = capsys.readouterr()
    assert "Runner" not in said.out + said.err
    assert events == SANDBOX_UP
