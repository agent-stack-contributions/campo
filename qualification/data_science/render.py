"""Render the two artifacts the regression step compares.

The acceptance step asks a plain question: a sandbox that leaves
`network_zones`, `experiments` and the compute queue out must render byte for
byte what a default sandbox renders. Both artifacts come from the
repository's own renderers:

* the firewall body `install.guarded_network` hands to `nft`;
* the compose document `team.compose` builds for the installed slots.

Nothing here reaches a network or a guest, so the comparison also runs in
continuous integration. The caller stages a guest directory first, the same
way the tests next to those renderers do.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest import mock

from control_plane import run_record
from control_plane.sandbox import guest_network, install, settings, team

# The settings this slice adds. A default sandbox simply leaves them out. The
# sandbox YAML spells the queue `compute.queue`; the acceptance step calls it
# `compute_queue`, so both names count as removed.
ADDED_KEYS = ("network_zones", "experiments", "compute", "compute_queue")
REPO = Path(__file__).resolve().parents[2]
POLICY_DIR = Path(install.__file__).parent
COMPOSE_BASE = "components/agent-runtime/hermes/hire/profile.compose.yml"
# The committed snapshot of the default renderer: main at 84b04de, with one
# model, a package proxy and the uplink `ens3`.
DEFAULT_RULES = REPO / "tests/fixtures/network_zones/setup.nft"
RESEARCH_RULE = 'iifname "campo-research" oifname @uplinks'


def strip(config: dict[str, Any]) -> dict[str, Any]:
    """Return the configuration with the settings this slice adds removed."""
    return {key: value for key, value in config.items() if key not in ADDED_KEYS}


def load(path: Path) -> dict[str, Any]:
    """Load one sandbox YAML the way the installer loads it."""
    return settings.load(path, default_revision=lambda: "0" * 40)


def stage(root: Path, private: Path) -> None:
    """Lay out what a live guest has, without touching the host."""
    package = root / "control_plane/sandbox"
    package.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in install.POLICY_FILES.values():
        (package / name).write_bytes((POLICY_DIR / name).read_bytes())
    for directory in (private, private / "team"):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # A managed install starts from the team env file, so stage one.
    (private / "paperclip.env").write_text("PAPERCLIP_API_URL=http://paperclip:3000\n")
    # The default snapshot was taken with one model and one package proxy.
    settings.atomic_json(private / "model.json", {"name": "local", "port": 11434})
    settings.atomic_json(private / "packages.json", {"port": 18443})


def install_slots(private: Path, *, uid: int = team.FIRST_UID) -> int:
    """Record one installed slot, so compose has a worker to describe."""
    row = team.slot_entry((uid, team.GATEWAY_PORT, team.GATEWAY_PORT + 1))
    settings.atomic_json(private / "team" / team.POLICY, {"slots": [row]})
    return uid


def nft_ruleset(root: Path, private: Path, *, policy: str) -> str:
    """Return the firewall body the installer would load, without loading it."""
    applied: list[str] = []

    def run(*args: str, capture: bool = False, data: str | None = None) -> str:
        if args[:2] == ("ip", "-4"):
            return '[{"dev": "ens3"}]'
        if args[:2] == ("ip", "-6"):
            return "[]"
        if args == ("sudo", "nft", "-f", "-"):
            applied.append(data or "")
        return ""

    with (
        mock.patch.object(install, "ROOT", root),
        mock.patch.object(install, "PRIVATE", private),
        mock.patch.object(install, "closed_guest", return_value=False),
        mock.patch.object(install, "run", run),
    ):
        install.guarded_network(policy=policy, install_tools=False)
    if len(applied) != 1:
        raise RuntimeError("The installer did not load exactly one firewall body.")
    return applied[0]


def _plant(root: Path, private: Path, config: dict[str, Any], repo: Path | None) -> int:
    stage(root, private)
    if repo is not None:
        base = root / COMPOSE_BASE
        base.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        base.write_bytes((repo / COMPOSE_BASE).read_bytes())
    return install_slots(private)


def rules_for(
    config: dict[str, Any], root: Path, private: Path, *, repo: Path | None = None
) -> str:
    """Render the firewall body one configuration asks for."""
    _plant(root, private, config, repo)
    policy = _policy(config)
    return nft_ruleset(root, private, policy=policy)


def compose_for(
    config: dict[str, Any], root: Path, private: Path, *, repo: Path | None = None
) -> str:
    """Render the compose document one configuration asks for, as JSON text."""
    uid = _plant(root, private, config, repo)
    zones = {uid: team.ZONE_RESEARCH} if "network_zones" in config else None
    document = team.compose(
        root,
        private,
        "hermes:qualification",
        private / "bridge",
        mounts=None,
        zones=zones,
        research_vault="none",
    )
    text = json.dumps(document, indent=2, sort_keys=True)
    return text.replace(str(root), "<repo>").replace(str(private), "<private>")


def _policy(config: dict[str, Any]) -> str:
    """The firewall policy the configuration selects."""
    return guest_network.SPLIT if "network_zones" in config else install.SETUP


def rendered(
    config: dict[str, Any], root: Path, private: Path, *, repo: Path | None = None
) -> dict[str, str]:
    """Render both artifacts for one configuration, in a throwaway guest."""
    rules = rules_for(config, root, private, repo=repo)
    compose = compose_for(config, root, private, repo=repo)
    return {
        "rules": rules,
        "compose": compose,
        "rules_sha256": run_record.hash_bytes(rules.encode("utf-8")),
        "compose_sha256": run_record.hash_bytes(compose.encode("utf-8")),
    }
