"""Check which local images the installer trusts when a build is interrupted."""

import json
from subprocess import CalledProcessError
from unittest.mock import Mock

import pytest

from control_plane.sandbox import cache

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
ID = "{{.Id}}"
LABELED = "{{.Id}} {{json .Config.Labels}}"


@pytest.fixture(autouse=True)
def pinned_build_inputs(monkeypatch):
    monkeypatch.setattr(
        cache,
        "build_pins",
        lambda _root: {
            "CAMPO_PAPERCLIP_REPORTING_LINE_IMAGE": PIN,
            "CAMPO_HERMES_STANDING_INPUTS": INPUTS,
            "CAMPO_HERMES_MANAGED_INPUTS": INPUTS,
        },
    )
    monkeypatch.setattr(cache, "image_input_digest", Mock(return_value=INPUTS))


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
def test_paperclip_builds_on_a_miss_and_checks_the_result(before, after, monkeypatch):
    run = Mock(side_effect=[before, "", after])
    monkeypatch.setattr(cache, "run", run)
    if after == PIN:
        assert cache.paperclip_runtime() == PIN
    else:
        with pytest.raises(RuntimeError, match="the sandbox pin"):
            cache.paperclip_runtime()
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
