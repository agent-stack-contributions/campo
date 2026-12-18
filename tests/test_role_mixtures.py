"""Validate the declarative role benchmark mixtures catalog and schema."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, quote_plus, urlparse

import jsonschema
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = REPO_ROOT / "config" / "catalog" / "role-mixtures.yml"
SCHEMA_PATH = REPO_ROOT / "config" / "schemas" / "role-mixtures.schema.json"


def _load_catalog() -> dict[str, Any]:
    return cast(
        dict[str, Any], yaml.safe_load(CATALOG_PATH.read_text(encoding="utf-8"))
    )


def _load_schema() -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(SCHEMA_PATH.read_text(encoding="utf-8")))


def test_role_mixtures_catalog_matches_schema() -> None:
    catalog = _load_catalog()
    schema = _load_schema()
    jsonschema.Draft202012Validator(schema).validate(catalog)


def test_role_mixtures_cover_expected_roles_weights_and_builder_urls() -> None:
    catalog = _load_catalog()
    filters = catalog["default_filters"]
    mixtures = catalog["mixtures"]

    assert set(mixtures) == {
        "engineering",
        "architecture-review",
        "ops-enterprise",
        "data-science-research",
    }

    seen_roles: set[str] = set()
    for mix in mixtures.values():
        assert sum(mix["weights"].values()) == 100
        seen_roles.update(mix["roles"])

        parsed = urlparse(mix["builder_url"])
        assert parsed.scheme == "https"
        assert parsed.netloc == "mypriors.com"
        encoded = parse_qs(parsed.query)["i"][0]
        weight_spec = ",".join(f"{bid}:{w}" for bid, w in mix["weights"].items())
        expected = (
            f"{mix['name']}|{weight_spec}"
            f"|strict={mix['strictness']}"
            f"|var={filters['variants']}"
            f"|after={filters['released_after']}"
        )
        assert encoded == expected
        # Confirm urlencode compatibility with Priors index links.
        assert f"i={quote_plus(expected, safe=':,=')}" in mix["builder_url"]

    assert {
        "engineering",
        "lead",
        "architecture",
        "reviewer",
        "secretary",
        "operations",
        "data-science",
        "research",
    } <= seen_roles


@pytest.mark.parametrize(
    "mutator",
    [
        lambda d: d.update(extra_key=True),
        lambda d: d.update(mcp_url="http://mypriors.com/mcp"),
        lambda d: d["mixtures"]["engineering"].update(strictness=101),
        lambda d: d["mixtures"]["engineering"]["weights"].update(
            {"aa-frontiercode-2-0": 0}
        ),
        lambda d: d["mixtures"]["engineering"]["roles"].append("Invalid Role"),
    ],
)
def test_role_mixtures_schema_rejects_invalid_catalog(
    mutator: Callable[[dict[str, Any]], Any],
) -> None:
    schema = _load_schema()
    validator = jsonschema.Draft202012Validator(schema)
    doc = copy.deepcopy(_load_catalog())
    mutator(doc)
    with pytest.raises(jsonschema.ValidationError):
        validator.validate(doc)
