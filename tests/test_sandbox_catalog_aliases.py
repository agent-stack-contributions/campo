"""Catalog alias diagnostics stay actionable and collision-free."""

from typing import Any

import pytest

from control_plane.common.constants import SLUG, SLUG_MAX_LENGTH
from control_plane.sandbox import models


def test_catalog_alias_suggestion_avoids_existing_keys():
    catalog: dict[str, Any] = {
        "gpt-6.3-astra": {"name": "qwen3:8b", "port": 11434},
        "gpt-6-3-astra": {"name": "qwen3:8b", "port": 11434},
    }
    with pytest.raises(models.CatalogAliasError) as error:
        models.validate_catalog_aliases(catalog)
    suggestion = error.value.suggestion
    assert suggestion == "gpt-6-3-astra-2"
    assert suggestion not in catalog


def test_catalog_alias_suggestion_stays_within_the_shared_slug_length():
    longest = "a" * SLUG_MAX_LENGTH
    catalog: dict[str, Any] = {f"{longest}.": {}, longest: {}}
    with pytest.raises(models.CatalogAliasError) as error:
        models.validate_catalog_aliases(catalog)
    suggestion = error.value.suggestion
    assert suggestion is not None
    assert len(suggestion) <= SLUG_MAX_LENGTH
    assert SLUG.fullmatch(suggestion)
    assert suggestion not in catalog


def test_non_string_catalog_alias_asks_for_a_quoted_key():
    with pytest.raises(models.CatalogAliasError) as error:
        models.validate_catalog_aliases({1: {}})
    message = str(error.value)
    assert "quote" in message.lower()
    assert "'1'" in message
    assert error.value.suggestion is None
