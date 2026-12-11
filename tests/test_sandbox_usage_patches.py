"""Check that sandbox images carry the upstream usage-reporting changes."""

from unittest.mock import Mock

import pytest

from control_plane.sandbox import cache, install

RECIPE = install.ROOT / "components/build"
USAGE_PATCHES = (
    ("components/agent-runtime/hermes/image", "hermes-served-runtime.patch"),
    ("components/agent-runtime/hermes/image", "hermes-cache-tokens.patch"),
    ("components/agent-runtime/hermes/image", "hermes-run-cost.patch"),
    ("components/orchestration/paperclip/image", "paperclip-hermes-cache-reads.patch"),
    ("components/orchestration/paperclip/image", "paperclip-hermes-served-model.patch"),
    ("components/orchestration/paperclip/image", "paperclip-hermes-cache-writes.patch"),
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
            "components/build/build.sh",
            "hermes",
            "baseline",
            cache.STANDING_HERMES_TAG,
        )
    ]


@pytest.mark.parametrize(("directory", "patch"), USAGE_PATCHES)
def test_runtime_images_carry_the_usage_patches(directory, patch):
    assert f'overlay "$work/source" {patch}' in (RECIPE / "build.sh").read_text()
    assert f"{directory}/{patch}" in cache.INPUTS


def test_run_cost_patch_is_applied_after_the_cache_token_patch():
    """`hermes-run-cost.patch` edits the usage block `hermes-cache-tokens.patch` adds."""
    recipe = (RECIPE / "build.sh").read_text()
    assert recipe.index(
        'overlay "$work/source" hermes-cache-tokens.patch'
    ) < recipe.index('overlay "$work/source" hermes-run-cost.patch')


@pytest.mark.parametrize(("directory", "patch"), USAGE_PATCHES)
def test_usage_patches_name_their_upstream_source(directory, patch):
    first_line = (install.ROOT / directory / patch).read_text().splitlines()[0]
    assert first_line.startswith("Upstream: ")
