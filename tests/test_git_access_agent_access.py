"""Check the one interface through which control_plane loads Forgejo agent access."""

import ast
import subprocess
import sys
from pathlib import Path

from control_plane.git_access import agent_access
from control_plane.sandbox import (
    access_check,
    forge_access_config,
    lead_access,
    repository_access,
    team,
)

ROOT = Path(__file__).parents[1]
ADAPTER = Path("control_plane/git_access/agent_access.py")
MODULE_PATH = "components.git-host"


def names_component(source: str) -> bool:
    """Say whether Python source names the hyphenated components package.

    Every way to import that package needs its dotted name as a string, whether it is
    passed whole, built with an f-string, or joined from parts. So the check looks
    at all string constants, not only `import_module` calls.
    """
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if MODULE_PATH in node.value:
                return True
    return False


def test_only_the_adapter_names_the_component_package():
    found = sorted(
        str(path.relative_to(ROOT))
        for path in (ROOT / "control_plane").rglob("*.py")
        if names_component(path.read_text())
    )
    assert found == [str(ADAPTER)]


def test_the_scan_finds_each_way_to_name_the_package():
    assert names_component('import_module("components.git-host.forgejo.x")')
    assert names_component('name = "components.git-host.forgejo.agent-access"')
    assert names_component('import_module(f"components.git-host.{part}")')
    # A file path, as in the Compose mount in team.py, is not an import.
    assert not names_component('mount = "components/git-host/forgejo/agent-access"')


def test_the_adapter_shares_one_refusal_class_with_reconcile():
    access = agent_access.reconcile()
    assert access.Refusal is agent_access.policy.Refusal
    assert access.tokens is agent_access.tokens
    assert access.Enrollment is agent_access.policy.Enrollment


def test_sandbox_callers_use_the_adapter_modules():
    # vars(), because these modules use the names without re-exporting them.
    assert vars(team)["tokens"] is agent_access.tokens
    assert vars(access_check)["tokens"] is agent_access.tokens
    assert vars(forge_access_config)["policy"] is agent_access.policy
    assert vars(repository_access)["policy"] is agent_access.policy
    assert vars(lead_access)["agent_access"] is agent_access


def test_reconcile_loads_only_on_first_use():
    script = (
        "import sys\n"
        "from control_plane.git_access import agent_access\n"
        "name = agent_access.PACKAGE + '.reconcile'\n"
        "assert name not in sys.modules, 'loaded early'\n"
        "agent_access.reconcile()\n"
        "assert name in sys.modules\n"
    )
    # A fresh interpreter, because the test run has already loaded reconcile.
    subprocess.run([sys.executable, "-c", script], cwd=ROOT, check=True)  # noqa: S603
