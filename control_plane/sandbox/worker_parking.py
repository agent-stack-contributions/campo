"""Publish the guest parking policy only after the stack and board are ready."""

import sys
from pathlib import Path
from typing import Any

from control_plane.sandbox import (
    approvals,
    dashboard_lease,
    managed_models,
    services,
    settings,
    team,
    worker_runtime,
    zone_placement,
)

# Never enable parking from a missing guest request or a failed refresh.
FAIL_SAFE = {"enabled": False, "warm": 0, "idle_minutes": 15}
# Present when nobody set `enabled`: Campo may leave parking off instead of failing.
AUTOMATIC = "automatic"
PINS = "board-pins.json"
PROFILES = "board-profiles.json"


def parse(conf: dict[str, Any], memory_gib: int, *, managed: bool) -> dict[str, Any]:
    if not managed:
        return {}
    # Constraint: an idle worker holds about 306 MiB, so 2, 4 and 6 warm workers
    # hold about 0.6, 1.2 and 1.8 GiB that Paperclip, Zulip and busy workers share.
    # Too many warm workers, or too long an idle time, risks running a small VM out
    # of memory. Too few or too short means more turns wait for a cold start, and
    # background jobs inside a worker stop sooner. The 16 and 24 GiB steps and 15
    # minutes are owner choices, not measured optimums. Before changing any of
    # them, measure available guest memory and first-turn latency under a burst
    # of eight wakes at 16, 24 and 32 GiB.
    warm = 2 if memory_gib <= 16 else 4 if memory_gib <= 24 else 6
    chosen = settings.mapping(
        conf.get("worker_parking", {}), {*FAIL_SAFE, AUTOMATIC}, "worker_parking"
    )
    policy = {"enabled": True, "warm": warm, "idle_minutes": 15} | chosen
    # Saved settings keep this mark, so a default is never mistaken for a request.
    if "enabled" not in chosen or chosen.get(AUTOMATIC) is True:
        policy[AUTOMATIC] = True
    else:
        policy.pop(AUTOMATIC, None)
    if type(policy["enabled"]) is not bool:
        raise ValueError("worker_parking.enabled must be true or false")
    if approvals.parse(conf.get("agent_approvals", approvals.DEFAULT)) != "off":
        policy["enabled"] = False
    # Match both Paperclip readers in paperclip-worker-parking.patch: beyond 1024 workers or seven days they ignore
    # the policy. Retest both boundaries and the Paperclip sweep together.
    settings.integer(policy["warm"], 0, 1024, "worker_parking.warm")
    settings.integer(policy["idle_minutes"], 1, 10080, "worker_parking.idle_minutes")
    return {"worker_parking": policy}


def refresh(
    private: Path,
    *,
    policy: dict[str, Any] | None = None,
    add: dict[str, int] | None = None,
    remove: int | None = None,
) -> None:
    directory = private / "team"
    path = directory / worker_runtime.PARKING
    with worker_runtime.state_lock(private):
        try:
            pins = managed_models.read(private / PINS)
            if not isinstance(pins, dict) or any(
                type(port) is not int or not 1 <= port <= 65535
                for port in pins.values()
            ):
                raise ValueError("Invalid board pins")
            if add or remove is not None:
                pins = {key: port for key, port in pins.items() if port != remove} | (
                    add or {}
                )
                settings.atomic_json(private / PINS, pins)
            if policy is None:
                if not path.exists():
                    return
                policy = managed_models.read(path)
            zones = zone_placement.zones(directory)
            ports = set(pins.values()) | {
                port
                for uid, port, _ in team.slots(private)
                if zones.get(uid) == team.ZONE_RESEARCH
            }
            settings.atomic_json(path, policy | {"pinned_ports": sorted(ports)})
        except Exception:
            settings.atomic_json(path, FAIL_SAFE | {"pinned_ports": []})
            raise


def pin(directory: Path, agent: dict[str, Any]) -> None:
    slot = managed_models.slot_for(directory, agent)
    refresh(directory.parent, add={agent["id"]: int(slot["port"])})


def retire(private: Path, slot: object) -> None:
    if not isinstance(slot, dict):
        raise ValueError("Invalid retired slot")
    refresh(private, remove=int(slot["port"]))


def backfill(private: Path) -> None:
    directory = private / "team"
    profiles = managed_models.read(private / PROFILES)
    if not profiles:
        return
    api = team.paperclip_owner(directory, managed_models.read(directory / team.POLICY))
    for agent_id in profiles:
        try:
            agent = api.object(f"/api/agents/{agent_id}")
            if agent["status"] != "terminated":
                pin(directory, agent)
        except Exception as error:
            raise RuntimeError(f"Cannot pin board agent {agent_id}") from error


def require_image() -> None:
    from control_plane.sandbox import cache, install

    pins = cache.build_pins(install.ROOT)
    inputs = cache.image_input_digest(cache.PAPERCLIP_NAME, install.ROOT)
    digest = cache.paperclip_pin(pins, inputs)
    if not digest or pins.get("CAMPO_PAPERCLIP_REPORTING_LINE_PUBLISHED") != "1":
        raise RuntimeError("No published Paperclip parking image matches these inputs")
    server = services.container("paperclip", "server")
    image = services.docker("inspect", "--format", "{{.Image}}", server).strip()
    cache.require_pin(image, digest)


def guest_policy(request: dict[str, Any]) -> dict[str, Any]:
    policy = request.get("worker_parking", FAIL_SAFE)
    return {key: policy[key] for key in FAIL_SAFE}


def prepare(private: Path, state: Path, request: dict[str, Any]) -> None:
    directory = private / "team"
    if not any(
        (directory / name).exists()
        for name in (worker_runtime.PARKING, worker_runtime.STATE)
    ):
        return
    policy = guest_policy(request)
    refresh(private, policy=policy | {"enabled": False})
    mode = request.get("agent_approvals", approvals.mode(private))
    if not policy["enabled"] or mode != "off":
        dashboard_lease.clear_profiles_and_wake(private, state)


def turn_on(private: Path, request: dict[str, Any], policy: dict[str, Any]) -> bool:
    try:
        require_image()
    except RuntimeError as error:
        if not request["worker_parking"].get(AUTOMATIC):
            raise
        print(
            f"WARNING: worker parking is left off: {error}. Workers stay running. "
            "Apply again with a matching Paperclip build to turn it on.",
            file=sys.stderr,
        )
        return False
    backfill(private)
    refresh(private, policy=policy)
    return True


def finish(private: Path, request: dict[str, Any]) -> None:
    from control_plane.sandbox import install

    directory = private / "team"
    if not directory.is_dir() or not (
        "worker_parking" in request or (directory / worker_runtime.PARKING).exists()
    ):
        return
    policy = guest_policy(request)
    refresh(private, policy=policy | {"enabled": False})
    if not policy["enabled"] or approvals.mode(private) != "off":
        return

    def wake_parked() -> None:
        # Paperclip still wakes parked workers for new work while parking is off, so a
        # failed apply can leave them stopped. An image that fails the check may lack
        # that support, and then nothing else would wake them.
        if (directory / worker_runtime.STATE).exists():
            dashboard_lease.clear_profiles_and_wake(private, install.STATE)

    try:
        turned_on = turn_on(private, request, policy)
    except Exception:
        try:
            wake_parked()
        except Exception as error:
            # The first error is the one to repair, so it must stay the result.
            print(f"WARNING: {error}. Apply again to wake it.", file=sys.stderr)
        raise
    if not turned_on:
        wake_parked()
