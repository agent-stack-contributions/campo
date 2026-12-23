"""Check that sandbox images carry the upstream usage-reporting changes."""

from pathlib import Path

import pytest

from control_plane.sandbox import cache, install

VARIANTS = (("baseline", "managed"), ("baseline", "managed", "reporting-line"))


@pytest.mark.parametrize(
    ("series", "variants"), list(zip(cache.PATCH_SERIES, VARIANTS, strict=True))
)
def test_series_lists_every_patch_once_with_valid_variants(series, variants):
    path = install.ROOT / series
    content = path.read_bytes()
    assert content.endswith(b"\n")
    entries = cache.patch_entries(content)
    rows = [
        line
        for line in content.decode().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert rows == [" ".join(entry) for entry in entries]
    names = [name for name, *_ in entries]
    assert sorted(names) == sorted(patch.name for patch in path.parent.glob("*.patch"))
    for name, *selected in entries:
        assert selected, name
        assert selected == [variant for variant in variants if variant in selected], (
            name
        )


def test_run_cost_patch_is_applied_after_the_cache_token_patch():
    """The run cost patch edits the usage block the cache token patch adds."""
    series = install.ROOT / cache.PATCH_SERIES[0]
    names = [name for name, *_ in cache.patch_entries(series.read_bytes())]
    assert names.index("hermes-cache-tokens.patch") < names.index(
        "hermes-run-cost.patch"
    )


def test_usage_patches_name_their_upstream_source():
    for series in cache.PATCH_SERIES:
        path = install.ROOT / series
        for name, *_ in cache.patch_entries(path.read_bytes()):
            if any(
                part in name
                for part in ("cache-", "served-", "run-cost", "reported-cost")
            ):
                assert path.with_name(name).read_text().startswith("Upstream: "), name


@pytest.mark.parametrize("series", cache.PATCH_SERIES)
def test_prepared_cache_key_tracks_series_and_each_patch(series):
    baseline = cache.input_digest(install.ROOT)
    entries = cache.patch_entries((install.ROOT / series).read_bytes())
    inputs = [series, *(str(Path(series).with_name(name)) for name, *_ in entries)]
    for changed in inputs:

        def read(path, changed=changed):
            content = (install.ROOT / path).read_bytes()
            return content + b"\n" if path == changed else content

        assert cache.digest_inputs(read) != baseline, changed


def test_adding_a_patch_to_the_series_adds_it_to_the_cache_key():
    series = cache.PATCH_SERIES[0]
    path = str(Path(series).with_name("hermes-example.patch"))
    files = {
        series: (install.ROOT / series).read_bytes()
        + b"hermes-example.patch baseline\n",
        path: b"patch content",
    }

    def read(name):
        return files[name] if name in files else (install.ROOT / name).read_bytes()

    before = cache.digest_inputs(read)
    files[path] = b"updated patch content"
    assert cache.digest_inputs(read) != before


def test_prepared_cache_tracks_the_shared_gateway_defaults():
    baseline = cache.input_digest(install.ROOT)

    def read(path):
        content = (install.ROOT / path).read_bytes()
        return content + b"\n" if path == cache.GATEWAY_DEFAULTS_INPUT else content

    assert cache.digest_inputs(read) != baseline
