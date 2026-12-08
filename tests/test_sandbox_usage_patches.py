"""Check that sandbox images carry the upstream usage-reporting changes."""

from unittest.mock import Mock

import pytest

from campo_app.sandbox import cache, install

RECIPE = install.ROOT / "recipes/runtime-images"
USAGE_PATCHES = (
    "hermes-served-runtime.patch",
    "hermes-cache-tokens.patch",
    "paperclip-hermes-cache-reads.patch",
    "paperclip-hermes-served-model.patch",
    "paperclip-hermes-cache-writes.patch",
)


def test_lead_hermes_uses_the_patched_baseline_image(monkeypatch):
    expected = "sha256:" + "c" * 64
    calls = []
    monkeypatch.setattr(cache, "run", lambda *args: calls.append(args))
    inspect_image = Mock(return_value=expected)
    monkeypatch.setattr(cache, "image_id", inspect_image)
    assert cache.standing_hermes() == expected
    inspect_image.assert_called_once_with(cache.STANDING_HERMES_TAG)
    assert calls == [
        (
            "recipes/runtime-images/build.sh",
            "hermes",
            "baseline",
            cache.STANDING_HERMES_TAG,
        )
    ]


@pytest.mark.parametrize("patch", USAGE_PATCHES)
def test_runtime_images_carry_the_usage_patches(patch):
    assert f'overlay "$work/source" {patch}' in (RECIPE / "build.sh").read_text()
    assert f"recipes/runtime-images/{patch}" in cache.INPUTS


@pytest.mark.parametrize("patch", USAGE_PATCHES)
def test_usage_patches_name_their_upstream_source(patch):
    first_line = (RECIPE / patch).read_text().splitlines()[0]
    assert first_line.startswith("Upstream: ")
