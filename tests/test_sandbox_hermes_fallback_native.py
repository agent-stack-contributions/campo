"""Run the fallback cases through the real Hermes functions in the pinned image."""

import json
import os
from pathlib import Path

import pytest
import yaml

from tests import hermes_fallback_rules as rules
from tests.native_hermes_hire.transport import docker
from tests.test_sandbox_claude_subscription import CLAUDE

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = """
import json, sys
from hermes_cli.config import _deep_merge
from hermes_cli.fallback_config import get_fallback_chain
cases = json.load(sys.stdin)
print(json.dumps({name: get_fallback_chain(_deep_merge(saved, update))
                  for name, (saved, update) in cases.items()}))
"""
pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_NATIVE_HERMES_FALLBACK") != "1",
    reason="requires Docker and the pinned Hermes image",
)


def hermes_image():
    catalog = yaml.safe_load((ROOT / "config/catalog/components.yml").read_text())
    return catalog["stack_catalog"]["hermes"]["image"]


def test_pinned_hermes_clears_a_fallback_like_the_copied_rules():
    cases = rules.cases(CLAUDE)
    output = docker(
        "run",
        "--rm",
        "-i",
        "--network",
        "none",
        "--entrypoint",
        "/opt/hermes/.venv/bin/python",
        hermes_image(),
        "-c",
        SCRIPT,
        input_data=json.dumps(cases),
    )
    real = json.loads(output.splitlines()[-1])
    copied = {
        name: rules.fallback_chain(rules.merge(saved, update))
        for name, (saved, update) in cases.items()
    }
    assert real == copied
    assert real["cleared"] == []
    assert real["omitted"] == [cases["omitted"][0]["fallback_model"]]
