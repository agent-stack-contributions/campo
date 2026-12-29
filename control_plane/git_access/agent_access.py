"""Load the Forgejo agent-access plugin's Python helpers for the control plane.

The plugin lives in `components/git-host/forgejo/agent-access/`. That folder is
mounted as one directory into the Paperclip container, and `reconcile.py` loads
`policy`, `tokens` and `reconcile_client` as its siblings, so the files cannot move
into `control_plane`. Their package path has hyphens, so a plain `import` statement
cannot name it. This module is the one place in `control_plane` that loads it; a
test keeps it that way. Callers import `policy` and `tokens` from here, which
import-linter can see.

Load through the package path, never by file name: then `policy.Refusal` is the same
class that `reconcile` raises. `reconcile` loads on first use, because it pulls in
the Forgejo client, which most callers don't need.
"""

from importlib import import_module
from types import ModuleType

PACKAGE = "components.git-host.forgejo.agent-access"


def load(name: str) -> ModuleType:
    """Return one module of the agent-access plugin, such as `policy`."""
    return import_module(f"{PACKAGE}.{name}")


policy = load("policy")
tokens = load("tokens")


def reconcile() -> ModuleType:
    """Return the plugin's reconcile module, loading it on first use."""
    return load("reconcile")
