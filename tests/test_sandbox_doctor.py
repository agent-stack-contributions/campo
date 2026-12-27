"""Doctor reports each expectation and names the role, capability and fix."""

import json
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from control_plane.git_access import check
from control_plane.sandbox import (
    cli,
    doctor,
    doctor_resources,
    doctor_runner,
    install,
    sync_review,
    team,
)
from tests.test_git_access_check import REPO, Forge

LEAD = "11111111-1111-4111-8111-111111111111"
OWNER_ONLY = {
    "enable_merge_whitelist": True,
    "merge_whitelist_usernames": ["owner"],
    "merge_whitelist_teams": [],
}


def connect_to(forge: Forge) -> Callable[[str, str], check.Call]:
    def connect(origin: str, token: str) -> check.Call:
        return lambda method, path, body: forge.request(method, path, token)

    return connect


def access(forge: Forge, **roles: str | None) -> list[doctor.Result]:
    wanted: dict[str, tuple[str | None, str | None]] = {
        name: (token, forge.logins[name]) for name, token in roles.items()
    }
    return doctor.access_results("http://forge", REPO, wanted, connect_to(forge))


def test_a_correct_grant_passes_with_one_line_per_role():
    results = access(Forge(), developer="dev-token", reviewer="rev-token")
    assert [(item.subject, item.ok) for item in results] == [
        ("role=developer", True),
        ("role=reviewer", True),
    ]


def test_a_removed_token_names_the_role_and_the_fix():
    results = access(Forge(), developer=None, reviewer="rev-token")
    failed = [item for item in results if not item.ok]
    assert [item.subject for item in failed] == ["role=developer capability=credential"]
    assert "Re-enroll" in failed[0].fix
    assert "role=developer capability=credential" in str(failed[0])


def test_merge_rights_name_the_role_and_capability():
    forge = Forge()
    forge.merge = {"reviewer"}
    results = access(forge, developer="dev-token", reviewer="rev-token")
    failed = [item for item in results if not item.ok]
    assert [item.subject for item in failed] == [
        "role=reviewer capability=merge-refused"
    ]
    assert "allowlist" in failed[0].fix


def test_a_missing_comment_scope_is_named():
    forge = Forge()
    forge.scopes["developer"] = False
    failed = [item for item in access(forge, developer="dev-token") if not item.ok]
    assert [item.subject for item in failed] == ["role=developer capability=comment"]


def test_doctor_calls_the_shared_access_check_without_a_copy(monkeypatch):
    seen = []

    def shared(origin, repository, roles, connect):
        seen.append((origin, repository, sorted(roles)))
        return []

    monkeypatch.setattr(check, "check_roles", shared)
    access(Forge(), developer="dev-token")
    assert seen == [("http://forge", REPO, ["developer"])]
    source = Path(doctor.__file__).read_text()
    for probe in ("user_can_merge", "permissions", "ABSENT_COMMENT", "/reviews"):
        assert probe not in source


def agents(*ids):
    return [{"id": value, "status": "idle"} for value in ids]


def test_review_gate_passes_with_a_lead_a_reviewer_and_an_owner_only_allowlist():
    results = doctor.review_gate_results(
        {"leadAgentId": LEAD}, agents(LEAD, "reviewer"), OWNER_ONLY
    )
    assert all(item.ok for item in results)
    assert {item.subject for item in results} == {
        "project lead",
        "reviewer",
        "main merge allowlist",
    }


@pytest.mark.parametrize(
    ("users", "teams"),
    [
        (["owner"], []),
        (["owner", "campo-merge", "extra"], []),
        (["owner", "campo-merge"], ["extra"]),
    ],
)
def test_autonomous_merge_requires_exact_allowlist(users, teams):
    rules = OWNER_ONLY.copy()
    rules.update(merge_whitelist_usernames=users, merge_whitelist_teams=teams)
    *_, merge = doctor.review_gate_results(
        {"leadAgentId": LEAD}, agents(LEAD, "reviewer"), rules, autonomous_merge=True
    )
    assert not merge.ok
    assert "expected only owner and campo-merge to merge" in merge.detail


def test_review_gate_fails_without_an_independent_reviewer():
    results = doctor.review_gate_results({"leadAgentId": LEAD}, agents(LEAD), None)
    failed = [item for item in results if not item.ok]
    assert [item.subject for item in failed] == ["reviewer"]
    assert "422" in failed[0].detail


def test_a_terminated_reviewer_does_not_count():
    rows = [*agents(LEAD), {"id": "gone", "status": "terminated"}]
    results = doctor.review_gate_results({"leadAgentId": LEAD}, rows, None)
    assert [item.subject for item in results if not item.ok] == ["reviewer"]


def test_review_gate_fails_without_a_lead():
    results = doctor.review_gate_results({}, agents("a", "b"), None)
    assert [item.subject for item in results if not item.ok] == ["project lead"]


def test_a_widened_merge_allowlist_is_named():
    widened = OWNER_ONLY | {"merge_whitelist_usernames": ["owner", "pc-dev"]}
    results = doctor.review_gate_results(
        {"leadAgentId": LEAD}, agents(LEAD, "r"), widened
    )
    failed = [item for item in results if not item.ok]
    assert [item.subject for item in failed] == ["main merge allowlist"]
    assert "pc-dev" in failed[0].detail


def test_a_shared_docker_host_fails_and_names_it():
    host = "unix:///var/run/docker.sock"
    (result,) = doctor.docker_host_results(host, host)
    assert not result.ok
    assert host in result.detail
    assert "own Docker host" in result.fix


def test_the_default_worker_host_counts_as_shared():
    (result,) = doctor.docker_host_results("unix:///var/run/docker.sock", None)
    assert not result.ok


def test_a_separate_runner_host_passes():
    (result,) = doctor.docker_host_results(
        "tcp://runner-host:2376", "unix:///var/run/docker.sock"
    )
    assert result.ok
    assert not result.skipped


@pytest.mark.parametrize("runner", [None, "-"])
def test_an_unknown_runner_host_is_skipped_not_passed(runner):
    """Doctor can't see the Runner's config, so it must not claim separation."""
    (result,) = doctor.docker_host_results(runner, "unix:///var/run/docker.sock")
    assert result.skipped
    assert str(result).startswith("SKIP check-environment runner docker host")
    assert "CAMPO_RUNNER_DOCKER_HOST" in str(result)
    assert doctor.render([result]).endswith("doctor: all 0 checks passed (1 skipped)")


def pin(root: Path, image_id: str) -> None:
    (root / "config/catalog").mkdir(parents=True, exist_ok=True)
    (root / doctor.CHECK_IMAGE_PIN).write_text(
        f"check_image:\n  image_id: {image_id}\n  tree: unbuilt\n"
    )


def test_check_image_states(tmp_path, monkeypatch):
    (result,) = doctor.check_image_results(tmp_path)
    assert result.ok
    assert result.skipped
    assert str(result).startswith("SKIP check-environment check image")
    assert "unchecked" in result.detail
    pin(tmp_path, "unbuilt")
    (result,) = doctor.check_image_results(tmp_path)
    assert not result.ok
    assert "build.sh" in result.fix
    pin(tmp_path, "sha256:abc")
    inspected: list[str] = []
    (result,) = doctor.check_image_results(tmp_path, inspected.append)
    assert result.ok
    assert result.skipped
    assert inspected == []
    assert "CAMPO_RUNNER_DOCKER_HOST" in str(result)
    host = "tcp://runner-host:2376"
    (result,) = doctor.check_image_results(tmp_path, inspected.append, docker_host=host)
    assert result.ok
    assert not result.skipped
    assert inspected == ["sha256:abc"]
    calls = []
    monkeypatch.setattr(doctor_runner, "docker", lambda *args: calls.append(args))
    assert doctor.check_image_results(tmp_path, docker_host=host)[0].ok
    assert calls == [("-H", host, "image", "inspect", "sha256:abc")]

    def missing(value):
        raise RuntimeError("No such image")

    (result,) = doctor.check_image_results(tmp_path, missing, docker_host=host)
    assert not result.ok
    assert "sha256:abc" in result.detail
    assert host in result.detail
    assert "Runner VM" in result.fix


def test_render_summarizes_and_counts_failures():
    ok = doctor.Result("forgejo", "role=developer", True)
    bad = doctor.Result("paperclip", "reviewer", False, "none", "Hire one.")
    assert doctor.render([ok]).endswith("doctor: all 1 checks passed")
    text = doctor.render([ok, bad])
    assert "FAIL paperclip reviewer: none\n  fix: Hire one." in text
    assert text.endswith("doctor: 1 of 2 checks failed")


@pytest.mark.parametrize("autonomous", [False, True])
def test_collect_changes_nothing(tmp_path, monkeypatch, autonomous):
    """Every call doctor makes is a read, or a request the server refuses. The one
    exception is Paperclip's owner sign-in, which creates a session and is mocked here."""
    sent = []

    class Paperclip:
        def object(self, path):
            sent.append(("GET", path))
            return {"leadAgentId": LEAD}

        def call(self, path, body=None, *, method=None, form=False):
            sent.append((method or ("POST" if body is not None else "GET"), path))
            return agents(LEAD, "reviewer")

    class Operator:
        def object(self, path):
            sent.append(("GET", path))
            users = ["campo-merge", "owner"] if autonomous else ["owner"]
            return OWNER_ONLY | {"merge_whitelist_usernames": users}

    managed = {"companyId": "c", "projectId": "p"}
    monkeypatch.setattr(sync_review, "owner", lambda directory: (Paperclip(), managed))
    monkeypatch.setattr(team, "admitted_repository", lambda directory: "project")
    monkeypatch.setattr(
        doctor, "forgejo_operator", lambda directory, origin=None: Operator()
    )
    from control_plane.sandbox import access_check

    access_check.save_status(
        tmp_path,
        {
            "agent": LEAD,
            "state": "ok",
            "checked_at": int(time.time()),
        },
    )
    monkeypatch.setattr(team, "ORGANIZATION", REPO.split("/")[0])
    monkeypatch.setattr(doctor, "ROOT", tmp_path)
    monkeypatch.delenv("CAMPO_RUNNER_DOCKER_HOST", raising=False)
    results = doctor.collect(tmp_path / "team", autonomous_merge=autonomous)
    assert all(method == "GET" for method, _ in sent)
    assert not [item for item in results if not item.ok], results


def test_cli_exposes_doctor_and_exits_with_the_guest_status(tmp_path, monkeypatch):
    lab = cli.Sandbox("limactl", tmp_path, "campo-fixture")
    monkeypatch.setattr(lab, "instance_status", lambda: "Running")
    monkeypatch.setattr(lab, "read", lambda: {})
    monkeypatch.setattr(lab, "_show_recovery", lambda source, config: None)
    monkeypatch.setattr(lab, "source", lambda config: "/src")
    monkeypatch.setattr(doctor_resources, "read_host_cgroup", lambda: None)
    calls = []

    def guest(*args, **kwargs):
        calls.append(args[-1])
        if args[-1] == "doctor" and kwargs.get("data") == b"{}":
            raise subprocess.CalledProcessError(1, "doctor")
        return b""

    monkeypatch.setattr(lab, "guest", guest)
    with pytest.raises(SystemExit) as exit_code:
        lab.doctor()
    assert exit_code.value.code == 1
    assert calls[-1] == "doctor"


def test_missing_access_status_fails_but_other_checks_still_run(tmp_path, monkeypatch):
    class Paperclip:
        def object(self, path):
            return {"leadAgentId": LEAD}

        def call(self, path, body=None, *, method=None, form=False):
            return agents(LEAD, "reviewer")

    class Operator:
        def object(self, path):
            return OWNER_ONLY

    managed = {"companyId": "c", "projectId": "p"}
    monkeypatch.setattr(sync_review, "owner", lambda d: (Paperclip(), managed))
    monkeypatch.setattr(team, "admitted_repository", lambda d: "project")
    monkeypatch.setattr(doctor, "forgejo_operator", lambda d, origin=None: Operator())
    monkeypatch.setattr(team, "ORGANIZATION", REPO.split("/")[0])
    monkeypatch.setattr(doctor, "ROOT", tmp_path)
    results = doctor.collect(tmp_path / "team")
    failed = [item for item in results if not item.ok]
    assert [item.subject for item in failed] == ["standing lead credential"]
    assert any(item.service == "paperclip" for item in results)
    assert any(item.service == "check-environment" for item in results)


def delivery_env(tmp_path: Path, mode: int = 0o600) -> Path:
    (tmp_path / "delivery").mkdir(exist_ok=True)
    environment = tmp_path / "delivery" / "delivery.env"
    environment.write_text("PAPERCLIP_API_KEY=x\n")
    environment.chmod(mode)
    return environment


def test_delivery_check_passes_an_active_timer_and_a_private_file(tmp_path):
    delivery_env(tmp_path)
    results = doctor.delivery_results(
        tmp_path, {"enabled": True}, lambda timer: "active"
    )
    assert [(item.subject, item.ok) for item in results] == [
        ("timer campo-delivery-reconcile.timer", True),
        ("environment private/delivery/delivery.env", True),
    ]
    assert "mode 0600" in str(results[1])


def test_delivery_check_skips_a_disabled_or_absent_block(tmp_path):
    for conf in (None, {}, {"enabled": False}):
        (result,) = doctor.delivery_results(tmp_path, conf, lambda timer: "active")
        assert result.skipped
        assert result.ok
        assert "delivery" in result.service
    assert doctor.render([result]).endswith("doctor: all 0 checks passed (1 skipped)")


def test_delivery_check_fails_a_missing_environment_file(tmp_path):
    (tmp_path / "delivery").mkdir()
    results = doctor.delivery_results(
        tmp_path, {"enabled": True}, lambda timer: "active"
    )
    failed = [item for item in results if not item.ok]
    assert [item.subject for item in failed] == [
        "environment private/delivery/delivery.env"
    ]
    assert "missing" in failed[0].detail
    assert "apply" in failed[0].fix


def test_delivery_check_fails_a_readable_environment_file(tmp_path):
    delivery_env(tmp_path, mode=0o644)
    results = doctor.delivery_results(
        tmp_path, {"enabled": True}, lambda timer: "active"
    )
    failed = [item for item in results if not item.ok]
    assert [item.subject for item in failed] == [
        "environment private/delivery/delivery.env"
    ]
    assert "0644" in failed[0].detail
    assert "group or other" in failed[0].detail


def test_delivery_check_fails_an_inactive_timer(tmp_path):
    delivery_env(tmp_path)
    results = doctor.delivery_results(
        tmp_path, {"enabled": True}, lambda timer: "inactive"
    )
    failed = [item for item in results if not item.ok]
    assert [item.subject for item in failed] == ["timer campo-delivery-reconcile.timer"]
    assert "inactive" in failed[0].detail
    assert "apply" in failed[0].fix


def test_delivery_check_skips_a_timer_systemd_cannot_report(tmp_path):
    delivery_env(tmp_path)
    results = doctor.delivery_results(tmp_path, {"enabled": True}, lambda timer: "")
    skipped = [item for item in results if item.skipped]
    assert [item.subject for item in skipped] == [
        "timer campo-delivery-reconcile.timer"
    ]
    assert all(item.ok for item in results)


def test_timer_state_reads_the_state_every_unit_can_report(monkeypatch):
    calls = []

    def fake_run(*argv, **kwargs):
        calls.append(argv)
        return "inactive\n"

    monkeypatch.setattr(install, "run", fake_run)
    assert doctor.timer_state("campo-delivery-reconcile.timer") == "inactive"
    assert calls == [
        (
            "systemctl",
            "show",
            "--value",
            "--property",
            "ActiveState",
            "campo-delivery-reconcile.timer",
        )
    ]


def test_timer_state_returns_empty_when_systemd_is_unreachable(monkeypatch):
    def unreachable(*argv, **kwargs):
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(install, "run", unreachable)
    assert doctor.timer_state("campo-delivery-reconcile.timer") == ""


def test_timer_state_keeps_the_state_a_failing_show_still_printed(
    tmp_path, monkeypatch
):
    """The reviewer's exact reproduction: a failing read must not hide "inactive"."""

    def failing_show(*argv, **kwargs):
        raise subprocess.CalledProcessError(3, argv, output="inactive")

    monkeypatch.setattr(install, "run", failing_show)
    assert doctor.timer_state("campo-delivery-reconcile.timer") == "inactive"
    delivery_env(tmp_path)
    results = doctor.delivery_results(tmp_path, {"enabled": True})
    failed = [item for item in results if not item.ok]
    assert [item.subject for item in failed] == ["timer campo-delivery-reconcile.timer"]
    assert "inactive" in failed[0].detail


def test_delivery_check_fails_a_down_timer_through_the_real_state_reader(
    tmp_path, monkeypatch
):
    """A stopped timer must fail through `timer_state`, not just a stub value.

    `is-active` exits non-zero for an inactive unit, so the old reader could never
    return "inactive" and this path was dead. `show --property ActiveState` exits 0.
    """
    delivery_env(tmp_path)
    monkeypatch.setattr(install, "run", lambda *argv, **kwargs: "inactive\n")
    results = doctor.delivery_results(tmp_path, {"enabled": True})
    failed = [item for item in results if not item.ok]
    assert [item.subject for item in failed] == ["timer campo-delivery-reconcile.timer"]
    assert "inactive" in failed[0].detail
    assert "FAIL delivery timer campo-delivery-reconcile.timer" in doctor.render(
        results
    )


def test_delivery_check_skips_a_non_mapping_block(tmp_path):
    blocks: list[object] = [None, True, "yes", 1, []]
    for conf in blocks:
        (result,) = doctor.delivery_results(tmp_path, conf)
        assert result.skipped
        assert result.ok


def test_cli_sends_the_delivery_block_to_the_guest_doctor(tmp_path, monkeypatch):
    lab = cli.Sandbox("limactl", tmp_path, "campo-fixture")
    monkeypatch.setattr(lab, "instance_status", lambda: "Running")
    monkeypatch.setattr(lab, "read", lambda: {"delivery": {"enabled": True}})
    monkeypatch.setattr(lab, "supports_doctor", lambda source: True)
    monkeypatch.setattr(lab, "_show_recovery", lambda source, config: None)
    monkeypatch.setattr(lab, "source", lambda config: "/src")
    monkeypatch.setattr(doctor_resources, "read_host_cgroup", lambda: None)
    sent = []

    def guest(*args, **kwargs):
        sent.append(kwargs.get("data"))
        return b""

    monkeypatch.setattr(lab, "guest", guest)
    lab.doctor()
    assert (payload := sent[-1]) is not None
    assert json.loads(payload) == {"delivery": {"enabled": True}}
