"""Opt-in Forgejo Actions: sandbox YAML, saved policy and offline workflow checks."""

from pathlib import Path

import pytest

from control_plane.sandbox import actions, organization, runner_vm, settings

REVISION = "a" * 40


def load(tmp_path, text):
    path = tmp_path / "sandbox.yml"
    path.write_text(f"revision: {REVISION}\n{text}")
    return settings.load(path, default_revision=lambda: REVISION)


@pytest.mark.parametrize("size", [False, {"warn_kb": 60, "fail_kb": 85}])
def test_size_overrides(size):
    env = actions.size_environment(actions.parse({"size_check": size}))
    expected = (
        {"CAMPO_SIZE_WARN_KB": "60", "CAMPO_SIZE_FAIL_KB": "85"}
        if size
        else {"CAMPO_SIZE_CHECK": "off"}
    )
    assert env == expected
    lane = {"label": "campo-lan", "uuid": "test"}
    images = {"tags": {"campo-lan": "base:test"}, "size_env": env}
    config = runner_vm.runner_config(3000, lane, images)
    assert expected.items() <= config["runner"]["envs"].items()


@pytest.mark.parametrize(
    "value", [True, {"warn_kb": 0}, {"fail_kb": 69}, {"warn_kb": True}, {"unknown": 1}]
)
def test_invalid_size_policy(value):
    with pytest.raises(ValueError, match="size_check"):
        actions.parse({"size_check": value})


def test_actions_are_off_without_the_key(tmp_path):
    assert "actions" not in load(tmp_path, "")
    assert actions.repositories(tmp_path) == frozenset()
    assert not actions.opted_in(tmp_path, "campo")


def test_the_key_round_trips_through_applied(tmp_path, monkeypatch):
    monkeypatch.setattr(actions, "require_runner_host", lambda conf: conf)
    conf = load(tmp_path, "actions:\n  repositories: [campo]\n  runner: {cpus: 3}\n")
    assert conf["actions"] == {
        "repositories": ["campo"],
        "runner": {"cpus": 3, "memory_gib": 4},
    }
    state = {
        "revision": REVISION,
        "vm": settings.DEFAULT_VM,
        "actions": conf["actions"],
    }
    assert settings.applied(state)["actions"] == conf["actions"]
    assert "actions" not in settings.applied(
        {k: v for k, v in state.items() if k != "actions"}
    )


@pytest.mark.parametrize(
    "text",
    [
        "actions: {unknown: 1}\n",
        "actions: [campo]\n",
        "actions: {repositories: campo}\n",
        "actions: {repositories: [campo, campo]}\n",
        "actions: {repositories: [Bad_Alias]}\n",
        "actions: {repositories: [1]}\n",
        "actions: {runner: {cpus: 0}}\n",
        "actions: {runner: {cpus: 4}}\n",
        "actions: {runner: {memory_gib: 1}}\n",
        "actions: {runner: {memory_gib: 9}}\n",
        "actions: {runner: {extra: 1}}\n",
    ],
)
def test_invalid_actions_settings_are_refused(tmp_path, text):
    with pytest.raises(ValueError, match=r"actions|Invalid|must"):
        load(tmp_path, text)


def test_saving_without_a_policy_turns_actions_off(tmp_path):
    actions.save(tmp_path, {"repositories": ["campo"]})
    assert actions.opted_in(tmp_path, "campo")
    actions.save(tmp_path, None)
    assert not actions.opted_in(tmp_path, "campo")


def test_the_merge_allowlist_of_an_opted_in_repository_is_not_reverted(monkeypatch):
    rules = {
        "enable_merge_whitelist": True,
        "merge_whitelist_usernames": ["chosen"],
        "merge_whitelist_teams": [],
    }
    forge = type("F", (), {})()
    forge.object = lambda path: rules
    forge.calls = []
    forge.call = lambda *a, **k: forge.calls.append(a)
    organization.protect(forge, "campo", preserve=True)
    assert forge.calls == []


def test_the_default_still_resets_the_merge_allowlist_to_the_owner():
    state = {"enable_merge_whitelist": True, "merge_whitelist_usernames": ["chosen"]}
    forge = type("F", (), {})()
    forge.calls = []
    forge.object = lambda path: dict(state)

    def call(path, body, method):
        forge.calls.append(body)
        state["merge_whitelist_usernames"] = body["merge_whitelist_usernames"]

    forge.call = call
    organization.protect(forge, "campo")
    assert forge.calls[0]["merge_whitelist_usernames"] == ["owner"]


GOOD = "jobs:\n  check:\n    runs-on: campo-offline\n    steps:\n      - run: true\n"


def test_a_campo_workflow_passes_the_offline_checks():
    assert actions.audit_workflow(".forgejo/workflows/check.yml", GOOD) == []


@pytest.mark.parametrize(
    ("path", "text", "problem"),
    [
        (".github/workflows/check.yml", GOOD, "live in .forgejo/workflows"),
        (".forgejo/workflows/a.yml", GOOD + "      - uses: x/y@v1\n", "remote actions"),
        (
            ".forgejo/workflows/a.yml",
            GOOD.replace("campo-offline", "ubuntu-24.04"),
            "ubuntu-24.04",
        ),
    ],
)
def test_the_offline_checks_reject_unsafe_workflows(path, text, problem):
    assert any(problem in line for line in actions.audit_workflow(path, text))


def test_the_qualified_fixture_has_no_remote_actions():
    text = Path("qualification/ci/native-delivery.fixture.yaml").read_text()
    assert not any(
        "remote actions" in p
        for p in actions.audit_workflow(".forgejo/workflows/f.yml", text)
    )


def test_the_docs_check_is_on_unless_the_yaml_turns_it_off(tmp_path, monkeypatch):
    monkeypatch.setattr(actions, "require_runner_host", lambda conf: conf)
    default = load(tmp_path, "actions:\n  repositories: [campo]\n")["actions"]
    # Unset stays unsaved, so an older release can still read the saved policy.
    assert "docs_check" not in default
    assert actions.docs_check(default) is True
    assert actions.docs_check(None) is True
    off = load(tmp_path, "actions:\n  repositories: [campo]\n  docs_check: false\n")
    assert off["actions"]["docs_check"] is False
    assert actions.docs_check(off["actions"]) is False
    actions.save(tmp_path, off["actions"])
    assert actions.opted_in(tmp_path, "campo")


@pytest.mark.parametrize("value", ["yes", "1", "'off'", "null"])
def test_a_docs_check_that_is_not_a_boolean_is_refused(tmp_path, value):
    with pytest.raises(ValueError, match="docs_check"):
        load(tmp_path, f"actions:\n  docs_check: {value}\n")
