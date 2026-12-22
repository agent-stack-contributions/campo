"""Place slots on the research bridge when their role asks for one.

Every slot starts on Paperclip's bridge. When a sandbox sets
`network_zones.research.roles`, a slot whose agent carries one of those roles
moves to `campo-research` behind its own relay; a slot whose agent stops
matching moves back. The move is recorded per slot, so the next apply either
keeps the slot where it is or reverses the last decision, and a sandbox that
never set `network_zones` never reads or writes any of this.
"""

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from control_plane.sandbox import capacity, network_zones, team, vault
from control_plane.sandbox.settings import atomic_json

# The zone policy as the last apply received it, normalized for this module.
POLICY = "network-zones.json"
# The bridge each placed slot runs on, keyed by slot user ID.
LEDGER = "hermes-slot-zones.json"


def saved_policy(directory: Path) -> dict[str, Any]:
    """The zone policy this sandbox last applied, or an empty policy."""
    path = directory / POLICY
    if not path.is_file():
        return {}
    policy: dict[str, Any] = json.loads(path.read_text())
    return policy


def save_policy(directory: Path, request: dict[str, Any]) -> None:
    """Record the zone policy so a later hire can place its own slot."""
    if "network_zones" not in request:
        (directory / POLICY).unlink(missing_ok=True)
        return
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_json(directory / POLICY, network_zones.parse(request))


def zones(directory: Path) -> dict[int, str]:
    """The bridge each placed slot runs on, by slot user ID."""
    path = directory / LEDGER
    if not path.is_file():
        return {}
    return {int(uid): str(zone) for uid, zone in json.loads(path.read_text()).items()}


def record(directory: Path, uid: int, zone: str) -> None:
    """Remember where one slot runs, so the next apply can compare."""
    from control_plane.sandbox import worker_parking

    placed = zones(directory) | {uid: zone}
    atomic_json(directory / LEDGER, {str(key): placed[key] for key in sorted(placed)})
    worker_parking.refresh(directory.parent)


def slot_of(directory: Path, agent: dict[str, Any]) -> team.Slot | None:
    """The slot whose gateway port the agent's managed profile dials."""
    config = agent.get("adapterConfig") or {}
    port = urlsplit(str(config.get("apiBaseUrl", ""))).port
    return next(
        (slot for slot in team.slots(directory.parent) if slot[1] == port), None
    )


def place(root: Path, private: Path, state: Path, slot: team.Slot, zone: str) -> None:
    """Re-render one slot for a zone and restart exactly its containers."""
    directory = private / "team"
    capacity.deploy(
        private,
        state,
        root,
        slot,
        zone=zone,
        research_vault=vault.research_vault(saved_policy(directory)),
    )
    record(directory, slot[0], zone)


def reconcile(root: Path, private: Path, state: Path) -> None:
    """Make every placement this sandbox recorded real again.

    An apply can follow a hand-replaced container or a `docker compose down`,
    so each slot the ledger names is deployed once more. A slot whose zone the
    policy no longer asks for returns to Paperclip's bridge. A sandbox that
    never placed a slot returns without doing work.
    """
    directory = private / "team"
    placed = zones(directory)
    if not placed:
        return
    policy = saved_policy(directory)
    known = {slot[0]: slot for slot in team.slots(private)}
    for uid, zone in sorted(placed.items()):
        slot = known.get(uid)
        if slot is not None:
            wanted = zone if network_zones.declared(policy, zone) else team.ZONE_PRIVATE
            place(root, private, state, slot, wanted)


def move(root: Path, private: Path, state: Path, agent: dict[str, Any]) -> str:
    """Place the agent's slot for its role and return the bridge it runs on."""
    directory = private / "team"
    policy = saved_policy(directory)
    wanted = network_zones.zone_for(policy, agent)
    if not policy and not zones(directory):
        # Nothing asks for a bridge and nothing was ever placed on one.
        return wanted
    slot = slot_of(directory, agent)
    if slot is None or zones(directory).get(slot[0], team.ZONE_PRIVATE) == wanted:
        return wanted
    place(root, private, state, slot, wanted)
    return wanted


def place_slot(directory: Path, row: dict[str, Any]) -> None:
    """Move a just-hired agent's empty slot onto the bridge its role asks for."""
    from control_plane.sandbox import install

    move(install.ROOT, directory.parent, install.STATE, row)
