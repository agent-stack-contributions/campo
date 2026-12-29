"""Check which local images the installer trusts when a build is interrupted."""

import json
from subprocess import CalledProcessError, TimeoutExpired
from unittest.mock import Mock

import pytest

from control_plane.sandbox import cache, install, settings, upgrade

PIN = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
INPUTS = "c" * 64
PAPERCLIP = cache.PAPERCLIP_RUNTIME_TAG
PAPERCLIP_BUILD = (
    "components/build/build.sh",
    "paperclip",
    "reporting-line",
    PAPERCLIP,
)
REGISTRY = "ghcr.io/henss/campo"
REF = f"{REGISTRY}/{cache.PAPERCLIP_NAME}@{PIN}"
PULL = ("docker", "pull", "--platform", "linux/amd64", REF)
TAG = ("docker", "tag", REF, PAPERCLIP)
ID = "{{.Id}}"
LABELED = "{{.Id}} {{json .Config.Labels}}"


@pytest.fixture(autouse=True)
def pinned_build_inputs(monkeypatch):
    pins = {
        "CAMPO_IMAGE_REGISTRY": REGISTRY,
        "CAMPO_PAPERCLIP_REPORTING_LINE_IMAGE": PIN,
        "CAMPO_PAPERCLIP_REPORTING_LINE_INPUTS": INPUTS,
        "CAMPO_PAPERCLIP_REPORTING_LINE_PUBLISHED": "1",
        "CAMPO_HERMES_STANDING_INPUTS": INPUTS,
        "CAMPO_HERMES_MANAGED_INPUTS": INPUTS,
    }
    monkeypatch.setattr(cache, "build_pins", lambda _root: pins)
    monkeypatch.setattr(cache, "image_input_digest", Mock(return_value=INPUTS))
    return pins


def inspect(tag: str, template: str = ID) -> tuple[str, ...]:
    return ("docker", "image", "inspect", "--format", template, tag)


def absent(tag: str) -> CalledProcessError:
    return CalledProcessError(1, inspect(tag), stderr=f"Error: No such image: {tag}\n")


def hermes_labels(variant: str, inputs: str = INPUTS) -> dict[str, str]:
    return {"org.campo.inputs": inputs, "org.campo.variant": variant}


def labeled(labels: dict[str, str] | None) -> str:
    return f"{OTHER} {json.dumps(labels)}\n"


@pytest.mark.parametrize("cached", [False, True])
def test_paperclip_reuses_only_the_pinned_id(cached, monkeypatch):
    run = Mock(return_value=PIN + "\n")
    monkeypatch.setattr(cache, "run", run)
    assert cache.paperclip_runtime(cached=cached) == PIN
    run.assert_called_once_with(*inspect(PAPERCLIP), capture=True)


@pytest.mark.parametrize("before", [OTHER, absent(PAPERCLIP)])
@pytest.mark.parametrize("after", [PIN, OTHER])
def test_paperclip_local_build_checks_the_result(before, after, monkeypatch):
    run = Mock(side_effect=[before, "", after])
    monkeypatch.setattr(cache, "run", run)
    if after == PIN:
        assert cache.obtain(cache.PAPERCLIP_NAME, source="local")["id"] == PIN
    else:
        with pytest.raises(RuntimeError, match="the sandbox pin"):
            cache.obtain(cache.PAPERCLIP_NAME, source="local")
    assert [entry.args for entry in run.call_args_list] == [
        inspect(PAPERCLIP),
        PAPERCLIP_BUILD,
        inspect(PAPERCLIP),
    ]


def test_prepared_paperclip_mismatch_fails_without_building(monkeypatch):
    run = Mock(return_value=OTHER)
    monkeypatch.setattr(cache, "run", run)
    with pytest.raises(RuntimeError, match="the sandbox pin"):
        cache.paperclip_runtime(cached=True)
    run.assert_called_once_with(*inspect(PAPERCLIP), capture=True)


@pytest.mark.parametrize(
    ("variant", "tag", "builder"),
    [
        ("baseline", cache.STANDING_HERMES_TAG, cache.standing_hermes),
        ("managed", cache.MANAGED_HERMES_TAG, cache.managed_hermes),
    ],
)
def test_hermes_builds_on_first_apply_and_reuses_on_retry(
    variant, tag, builder, monkeypatch
):
    correct = labeled(hermes_labels(variant))
    run = Mock(side_effect=[absent(tag), "", correct, correct])
    monkeypatch.setattr(cache, "run", run)
    assert builder() == OTHER
    assert builder() == OTHER
    assert [entry.args for entry in run.call_args_list] == [
        inspect(tag, LABELED),
        ("components/build/build.sh", "hermes", variant, tag),
        inspect(tag, LABELED),
        inspect(tag, LABELED),
    ]


@pytest.mark.parametrize(
    "labels", [None, {}, hermes_labels("baseline"), hermes_labels("managed", "old")]
)
def test_hermes_rebuilds_unlabeled_stale_or_wrong_variant_images(labels, monkeypatch):
    tag = cache.MANAGED_HERMES_TAG
    run = Mock(side_effect=[labeled(labels), "", labeled(hermes_labels("managed"))])
    monkeypatch.setattr(cache, "run", run)
    assert cache.managed_hermes() == OTHER
    assert run.call_args_list[1].args == (
        "components/build/build.sh",
        "hermes",
        "managed",
        tag,
    )


@pytest.mark.parametrize("cached", [False, True])
def test_hermes_rejects_an_image_that_never_matches(cached, monkeypatch):
    run = Mock(return_value=labeled(None))
    monkeypatch.setattr(cache, "run", run)
    with pytest.raises(RuntimeError, match="does not match the pinned build inputs"):
        cache.managed_hermes(cached=cached)
    assert run.call_count == (1 if cached else 3)


@pytest.mark.parametrize(
    "result",
    [
        "sha256:short",
        CalledProcessError(1, inspect(PAPERCLIP), stderr="daemon unavailable"),
    ],
)
def test_unexpected_inspection_results_do_not_trigger_a_build(result, monkeypatch):
    run = Mock(side_effect=[result])
    monkeypatch.setattr(cache, "run", run)
    with pytest.raises((RuntimeError, CalledProcessError)):
        cache.paperclip_runtime()
    run.assert_called_once_with(*inspect(PAPERCLIP), capture=True)


@pytest.mark.parametrize("builder", [cache.standing_hermes, cache.managed_hermes])
def test_hermes_rejects_stale_recorded_inputs_before_using_docker(builder, monkeypatch):
    run = Mock()
    monkeypatch.setattr(cache, "run", run)
    monkeypatch.setattr(cache, "image_input_digest", Mock(return_value="old"))
    with pytest.raises(RuntimeError, match=r"build inputs do not match pins\.env"):
        builder(cached=True)
    run.assert_not_called()


def test_prepared_hermes_checks_the_image_from_the_receipt(monkeypatch):
    standing = Mock(return_value=OTHER)
    monkeypatch.setattr(cache, "standing_hermes", standing)
    cache.verify_prepared_hermes(None)
    standing.assert_not_called()
    cache.verify_prepared_hermes(OTHER)
    with pytest.raises(RuntimeError, match="does not match the builder manifest"):
        cache.verify_prepared_hermes(PIN)
    assert [call.kwargs for call in standing.call_args_list] == [{"cached": True}] * 2


def test_paperclip_pulls_only_the_digest_and_tags_the_verified_image(monkeypatch):
    run = Mock(side_effect=[absent(PAPERCLIP), "", PIN, "", PIN])
    monkeypatch.setattr(cache, "run", run)
    assert cache.obtain(cache.PAPERCLIP_NAME) == {
        "id": PIN,
        "source": "registry",
        "pinned": True,
        "inputs": INPUTS,
    }
    assert [call.args for call in run.call_args_list] == [
        inspect(PAPERCLIP),
        PULL,
        inspect(REF),
        TAG,
        inspect(PAPERCLIP),
    ]


@pytest.mark.parametrize(
    "failure", [[CalledProcessError(1, PULL)], [TimeoutExpired(PULL, 2)], ["", OTHER]]
)
def test_paperclip_falls_back_to_pinned_build(failure, monkeypatch):
    run = Mock(side_effect=[absent(PAPERCLIP), *failure, "", PIN])
    monkeypatch.setattr(cache, "run", run)
    assert cache.obtain(cache.PAPERCLIP_NAME)["source"] == "built"
    calls = [call.args for call in run.call_args_list]
    assert calls[:2] == [inspect(PAPERCLIP), PULL]
    assert calls[-2:] == [PAPERCLIP_BUILD, inspect(PAPERCLIP)]
    assert TAG not in calls


def test_registry_qualification_does_not_fall_back(monkeypatch):
    run = Mock(side_effect=CalledProcessError(1, PULL))
    monkeypatch.setattr(cache, "run", run)
    with pytest.raises(CalledProcessError):
        cache.obtain(cache.PAPERCLIP_NAME, source="registry")
    run.assert_called_once_with(*PULL)


def test_changed_inputs_build_unpinned_without_reusing_or_pulling(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(cache, "image_input_digest", Mock(return_value="changed"))
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    run = Mock(side_effect=["", OTHER])
    monkeypatch.setattr(cache, "run", run)
    assert cache.prepare_paperclip(tmp_path, prepared=False, source="auto") == OTHER
    assert [call.args for call in run.call_args_list] == [
        PAPERCLIP_BUILD,
        inspect(PAPERCLIP),
    ]
    receipt = json.loads((tmp_path / cache.IMAGE_RECEIPT).read_text())
    assert receipt[cache.PAPERCLIP_NAME] == {
        "id": OTHER,
        "source": "built",
        "inputs": "changed",
        "pinned": False,
    }
    capsys.readouterr()
    cache.show_image_receipt(tmp_path)
    assert cache.UNPINNED_WARNING in capsys.readouterr().out


def test_unpublished_matching_pin_still_verifies_build(
    monkeypatch, pinned_build_inputs
):
    pinned_build_inputs["CAMPO_PAPERCLIP_REPORTING_LINE_PUBLISHED"] = "0"
    run = Mock(side_effect=[absent(PAPERCLIP), "", OTHER])
    monkeypatch.setattr(cache, "run", run)
    with pytest.raises(RuntimeError, match="the sandbox pin"):
        cache.obtain(cache.PAPERCLIP_NAME)
    assert [call.args for call in run.call_args_list] == [
        inspect(PAPERCLIP),
        PAPERCLIP_BUILD,
        inspect(PAPERCLIP),
    ]


def test_offline_unpinned_image_must_match_builder_receipt(monkeypatch):
    monkeypatch.setattr(cache, "image_input_digest", Mock(return_value="changed"))
    run = Mock(return_value=OTHER)
    monkeypatch.setattr(cache, "run", run)
    assert cache.paperclip_runtime(cached=True, receipt_id=OTHER) == OTHER
    with pytest.raises(RuntimeError, match="the sandbox pin"):
        cache.paperclip_runtime(cached=True, receipt_id=PIN)
    assert [call.args for call in run.call_args_list] == [inspect(PAPERCLIP)] * 2


def test_image_source_does_not_affect_applied_settings(monkeypatch):
    monkeypatch.setenv("CAMPO_BUILD_LOCAL", "1")
    assert cache.image_source() == "local"
    monkeypatch.delenv("CAMPO_BUILD_LOCAL")
    assert cache.image_source(build_local=True) == "local"
    monkeypatch.setenv("CAMPO_IMAGE_SOURCE", "regsitry")
    with pytest.raises(ValueError, match="auto, local, or registry"):
        cache.image_source()
    monkeypatch.delenv("CAMPO_IMAGE_SOURCE")
    state = {"revision": "a" * 40, "ports": {}}
    assert settings.applied(state | {"image_source": "local"}) == settings.applied(
        state
    )
    assert "image_source" not in settings.applied(state)


@pytest.mark.parametrize("source", ["auto", "local"])
def test_upgrade_builder_receives_resolved_image_source(tmp_path, monkeypatch, source):
    lab = Mock(
        lima="limactl",
        state=tmp_path / "state.json",
        drain_options=(),
        image_source=source,
    )
    builder = Mock(name="builder", lima="limactl", lima_home=tmp_path / "lima")
    builder.name = "campo-builder"
    builder.guest.return_value = b""
    monkeypatch.setattr(upgrade, "SandboxVM", lambda *_a, **_k: builder)
    monkeypatch.setattr(upgrade, "lima_config", Mock(return_value="vmType: qemu\n"))
    monkeypatch.setattr(upgrade, "command", Mock(return_value=b"tar-bytes"))
    archive = tmp_path / "bundle.tar"
    upgrade.build_bundle(lab, "a" * 40, archive)
    cache_calls = [c.args for c in builder.guest.call_args_list if "cache" in c.args]
    assert cache_calls
    assert cache_calls[0][:2] == ("env", f"CAMPO_IMAGE_SOURCE={source}")


@pytest.mark.usefixtures("guest")
def test_prepared_disk_reports_builder_source_without_network(monkeypatch):
    receipt = {"id": PIN, "source": "registry", "inputs": INPUTS, "pinned": True}
    settings.atomic_json(
        cache.PREPARED / "manifest.json",
        {"paperclip_image": PIN, "image_receipts": {cache.PAPERCLIP_NAME: receipt}},
    )
    install.PRIVATE.mkdir()
    run = Mock(return_value=PIN)
    monkeypatch.setattr(cache, "run", run)
    assert (
        cache.prepare_paperclip(install.PRIVATE, prepared=True, source="local") == PIN
    )
    run.assert_called_once_with(*inspect(PAPERCLIP), capture=True)
    assert json.loads((install.PRIVATE / cache.IMAGE_RECEIPT).read_text()) == {
        cache.PAPERCLIP_NAME: receipt
    }


@pytest.mark.parametrize(
    ("variant", "tag", "builder"),
    [
        ("baseline", cache.STANDING_HERMES_TAG, cache.standing_hermes),
        ("managed", cache.MANAGED_HERMES_TAG, cache.managed_hermes),
    ],
)
def test_hermes_pulls_published_image_from_registry_when_pinned(
    variant, tag, builder, pinned_build_inputs, monkeypatch
):
    name = "hermes-standing" if variant == "baseline" else "hermes-managed"
    pinned_build_inputs[cache.image_pin_key(name, "IMAGE")] = PIN
    pinned_build_inputs[cache.image_pin_key(name, "PUBLISHED")] = "1"
    ref = f"{REGISTRY}/{name}@{PIN}"
    correct = f"{PIN} {json.dumps(hermes_labels(variant))}\n"
    run = Mock(side_effect=[absent(tag), "", PIN, "", PIN, correct])
    monkeypatch.setattr(cache, "run", run)
    assert builder() == PIN
    assert [entry.args for entry in run.call_args_list] == [
        inspect(tag, LABELED),
        ("docker", "pull", "--platform", "linux/amd64", ref),
        inspect(ref),
        ("docker", "tag", ref, tag),
        inspect(tag),
        inspect(tag, LABELED),
    ]


def test_hermes_registry_pull_failure_falls_back_to_local_build(
    pinned_build_inputs, monkeypatch
):
    tag = cache.MANAGED_HERMES_TAG
    pinned_build_inputs["CAMPO_HERMES_MANAGED_IMAGE"] = PIN
    pinned_build_inputs["CAMPO_HERMES_MANAGED_PUBLISHED"] = "1"
    ref = f"{REGISTRY}/hermes-managed@{PIN}"
    correct = labeled(hermes_labels("managed"))
    run = Mock(
        side_effect=[
            absent(tag),
            CalledProcessError(1, ("docker", "pull", ref), stderr="denied"),
            "",
            correct,
        ]
    )
    monkeypatch.setattr(cache, "run", run)
    assert cache.managed_hermes() == OTHER
    assert ("components/build/build.sh", "hermes", "managed", tag) in [
        entry.args for entry in run.call_args_list
    ]


def _setup_builder_mock(tmp_path, monkeypatch):
    build_root = tmp_path / "build-temp"
    build_root.mkdir()
    lab = Mock(
        lima="limactl",
        state=tmp_path / "state.json",
        drain_options=(),
        image_source="auto",
    )
    builder = Mock(name="builder", lima="limactl", lima_home=build_root / "vm")
    builder.name = "campo-builder"
    builder.guest.return_value = b""
    builder.instance_status.return_value = "Running"

    def run_side_effect(*args, **_kwargs):
        if args and args[0] == "start" and len(args) > 3:
            lima_yaml = build_root / "vm" / "builder" / "lima.yaml"
            lima_yaml.parent.mkdir(parents=True, exist_ok=True)
            lima_yaml.write_text("arch: x86_64\n")
        return b""

    builder.run.side_effect = run_side_effect
    monkeypatch.setattr(upgrade, "mkdtemp", lambda **_kwargs: str(build_root))
    monkeypatch.setattr(upgrade, "SandboxVM", lambda *_a, **_k: builder)
    monkeypatch.setattr(upgrade, "lima_config", Mock(return_value="vmType: qemu\n"))
    monkeypatch.setattr(upgrade, "command", Mock(return_value=b"tar-bytes"))
    return lab, builder, build_root


def test_upgrade_builder_powers_off_without_paperclip_drain(tmp_path, monkeypatch):
    lab, builder, _build_root = _setup_builder_mock(tmp_path, monkeypatch)
    archive = tmp_path / "bundle.tar"
    upgrade.build_bundle(lab, "a" * 40, archive)
    builder.shutdown_for_snapshot.assert_not_called()
    builder.quiesce.assert_not_called()
    assert builder.poweroff.call_count == 2
    assert ("delete", builder.name) in [c.args for c in builder.run.call_args_list]


def test_upgrade_builder_cleanup_powers_off_after_failure(tmp_path, monkeypatch):
    lab, builder, build_root = _setup_builder_mock(tmp_path, monkeypatch)
    builder.guest.side_effect = RuntimeError("boom")
    archive = tmp_path / "bundle.tar"
    with pytest.raises(RuntimeError, match="boom"):
        upgrade.build_bundle(lab, "a" * 40, archive)
    builder.shutdown_for_snapshot.assert_not_called()
    assert builder.poweroff.call_count == 2
    assert ("delete", builder.name) in [c.args for c in builder.run.call_args_list]
    assert not build_root.exists()


def test_upgrade_reuses_collections_across_disposable_builders(tmp_path, monkeypatch):
    lab, builder, _ = _setup_builder_mock(tmp_path, monkeypatch)
    builder.guest.side_effect = lambda *args, **kwargs: (
        b"collection-archives\n" if args[0] == "ls" else b"collection tar"
    )
    upgrade.build_bundle(lab, "a" * 40, tmp_path / "first.tar")
    lab, builder, _ = _setup_builder_mock(tmp_path, monkeypatch)
    upgrade.build_bundle(lab, "b" * 40, tmp_path / "second.tar")
    calls = builder.guest.call_args_list
    restore = next(
        i for i, c in enumerate(calls) if c.kwargs.get("data") == b"collection tar"
    )
    assert calls[restore].args[:2] == ("tar", "-xf")
    assert restore < next(i for i, c in enumerate(calls) if "cache" in c.args)
