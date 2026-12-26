"""Journal sandbox changes independently of the VM and its last applied record."""

import json
import re
import subprocess
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn
from uuid import uuid4

from control_plane.sandbox import (
    access,
    diagnostics,
    models,
    preflight,
    runner_memory,
    runner_vm,
    settings,
    state,
    tidy,
    tool_preflight,
    update_idle,
    upgrade,
    vault,
)
from control_plane.sandbox.health import (
    check_host_model,
    check_host_proxy,
    endpoint_key,
    fallback_primary,
)
from control_plane.sandbox.shutdown import shutdown_for_restore, shutdown_for_snapshot

if TYPE_CHECKING:
    from control_plane.sandbox.cli import Sandbox


def default_revision(lab: "Sandbox") -> str:
    if lab.state.is_file():
        return settings.revision(lab.read()["revision"])
    if lab.pending.is_file():
        pending = json.loads(lab.pending.read_text())
        if pending["mode"] == "install":
            return settings.revision(pending["target"]["revision"])
    return lab.checkout_revision()


def default_access(lab: "Sandbox") -> dict[str, Any] | None:
    if lab.state.is_file():
        config = lab.read()
    elif lab.pending.is_file():
        config = json.loads(lab.pending.read_text())["target"]
    else:
        return settings.host_access()
    access = config.get("access")
    return settings.browser_access(access, lab.state.parent) if access else None


def sandbox_settings(
    lab: "Sandbox", file: Path, revision: str | None = None
) -> dict[str, Any]:
    loaded = settings.load(
        file.absolute(),
        default_revision=lambda: default_revision(lab),
        default_access=lambda: default_access(lab),
    )
    return loaded | {"revision": settings.revision(revision)} if revision else loaded


def review(
    lab: "Sandbox", file: Path | None, revision: str | None = None
) -> dict[str, Any] | None:
    """Show applied settings or a diff. Return the file's settings that were shown."""
    if file is None:
        if not lab.state.exists():
            raise RuntimeError(
                "No applied configuration. Give review a YAML file to preview."
            )
        print(settings.document(settings.export(lab.read())), end="")
        return None
    before = settings.applied(lab.read()) if lab.state.exists() else None
    proposed = sandbox_settings(lab, file, revision)
    delta = settings.difference(before, proposed)
    print(
        delta or "No YAML settings changed (apply also checks the private key file).",
        end="" if delta else "\n",
    )
    return proposed


def operation(lab: "Sandbox", desired: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if not lab.state.is_file():
        if lab.instance_status() is not None and not lab.pending.exists():
            raise RuntimeError(
                "A Lima VM already exists without Campo state; refusing to adopt it."
            )
        return "install", lab.new_record(desired)
    old = lab.read()
    previous = settings.applied(old)
    require_same_layout(previous, desired)
    mode = update_operation(old, previous, desired)
    target = old | desired
    for field in (
        "packages",
        "agent_models",
        "project_tools",
        "catalog",
        "agent_approvals",
        "board",
        "internet_access",
        "network_zones",
        "compute",
        "experiments",
        "worker_limits",
        "worker_parking",
        "vault",
        "files",
        "actions",
        "git_host",
    ):
        if field not in desired:
            target.pop(field, None)
    return mode, target


def require_same_layout(previous: dict[str, Any], desired: dict[str, Any]) -> None:
    for field in ("disk_gib", "base"):
        if previous["vm"][field] != desired["vm"][field]:
            raise RuntimeError(
                f"vm.{field} is fixed at creation; this VM will not be replaced."
            )
    if previous.get("access") != desired.get("access"):
        raise RuntimeError(
            "Browser hostnames are fixed at creation; use a new sandbox."
        )
    if previous.get("organization") != desired.get("organization"):
        raise RuntimeError("The organization seed applies to a new sandbox.")
    if bool(previous.get("model")) != bool(desired.get("model")):
        raise RuntimeError(
            "Adding or removing the agent changes the deployment topology; use a separate sandbox."
        )


def update_operation(
    old: dict[str, Any], previous: dict[str, Any], desired: dict[str, Any]
) -> str:
    if previous["revision"] != desired["revision"]:
        return "upgrade"
    # Reuse the shared-folder apply and rollback path when staging or the
    # research vault policy changes. Old guests cannot change network zones.
    if (
        previous.get("vault") != desired.get("vault")
        or previous.get("files") != desired.get("files")
        or (
            old.get("source")
            and previous.get("network_zones") != desired.get("network_zones")
        )
    ):
        return "vault"
    if old.get("source"):
        # A sandbox with workers reconciles their Compose settings through this path,
        # even when the model stays the same and only package settings change.
        if desired.get("model"):
            return "model"
        keys = ("packages", "project_tools", "internet_access", "network_zones")
        return (
            "packages"
            if any(previous.get(k) or desired.get(k) for k in keys)
            else "resume"
        )
    upgrade.check_legacy(previous, desired)
    return "resume"


def pending_target(
    lab: "Sandbox", mode: str, target: dict[str, Any], desired: dict[str, Any]
) -> dict[str, Any]:
    if lab.pending.exists():
        pending = json.loads(lab.pending.read_text())
        if pending["mode"] in ("upgrade", "vault", "recover"):
            raise RuntimeError(
                "An earlier update is incomplete. Run sandbox recover before applying again."
            )
        if pending["mode"] == "install":
            if settings.applied(pending["target"]) != desired:
                raise RuntimeError(
                    "Finish the initial apply with the original YAML, or destroy the incomplete VM explicitly."
                )
            target = pending["target"]
        elif mode in SNAPSHOT_MODES:
            raise RuntimeError(
                "Finish or revert the outstanding model/VM apply before upgrading."
            )
    return target


UPGRADE_ERRORS = (
    RuntimeError,
    OSError,
    ValueError,
    KeyError,
    subprocess.SubprocessError,
)
SNAPSHOT_MODES = {"upgrade", "vault"}


def snapshot_tag(value: str) -> str:
    if not re.fullmatch(r"campo-[0-9a-f]{32}", value):
        raise ValueError("Invalid Campo upgrade snapshot name.")
    return value


def delete_old_snapshot(lab: "Sandbox", value: str) -> None:
    tag = snapshot_tag(value)
    try:
        lab.run("snapshot", "delete", lab.name, "--tag", tag, capture_stderr=True)
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or b"").decode(errors="replace")
        # Matches Lima 2.x (verified on limactl 2.3.0) logrus stderr:
        # `msg="snapshot tag \"<tag>\" not found"` (as well as unescaped quotes).
        # Only the absence of this exact tag means cleanup has already happened;
        # re-verify tests/test_sandbox_upgrade_repairs.py against real
        # `limactl snapshot delete` stderr when upgrading Lima.
        if not re.search(
            rf'\bsnapshot tag (?:{tag}|\\?"{tag}\\?"|\'{tag}\') not found\b',
            detail,
        ):
            raise RuntimeError(detail.strip() or str(error)) from error


def snapshot_before_update(
    lab: "Sandbox", target: dict[str, Any], journal: dict[str, Any]
) -> None:
    """Stop the old sandbox and save the snapshot used for rollback."""
    old = lab.read()
    # Ubuntu's unattended upgrades can delay shutdown past the snapshot timeout.
    # A timeout here leaves the old mount in place. Rehearse detach with the
    # update service enabled, after any active package updates finish.
    print("Saving a recovery snapshot of the sandbox.", flush=True)
    shutdown_for_snapshot(lab)
    tag = snapshot_tag("campo-" + uuid4().hex)
    try:
        lab.run("snapshot", "create", lab.name, "--tag", tag)
    except UPGRADE_ERRORS:
        lab.boot(old)
        raise
    target["recovery_snapshot"] = tag
    journal["snapshot"] = tag
    settings.atomic_json(lab.pending, journal)


def preflight_models(config: dict[str, Any]) -> dict[str, str | None]:
    keys = {}
    seen: set[tuple[Any, ...]] = set()

    def check(role: str, route: dict[str, Any]) -> None:
        backup = route.get("fallback")
        if isinstance(backup, dict):
            # The role's key belongs to the fallback route; the primary is checked bare.
            check_route_model(backup, seen)
            keys[role] = endpoint_key(backup)
            primary = {
                name: value for name, value in route.items() if name != "fallback"
            }
            fallback_primary(partial(check_route_model, primary, seen), route, backup)
        else:
            check_route_model(route, seen)
            keys[role] = endpoint_key(route)

    assignments = models.assignments(config)
    for role, route in assignments.items():
        check(role, route)
    # Every catalog alias is reachable and keyed on its own, so `staff add
    # --model` can settle a teammate onto the alias instead of a role's
    # assignment.
    for alias, route in models.catalog(config).items():
        check(models.catalog_route_key(alias, assignments), route)
    return keys


def check_route_model(model: dict[str, Any], seen: set[tuple[Any, ...]]) -> None:
    key = endpoint_key(model)
    endpoint = model.get("endpoint")
    port = models.address(model, guest=False)[2]
    signature = (model["name"], endpoint, port, key)
    if signature in seen:
        return
    if model.get("transport") == models.CLAUDE:
        if not key:
            raise RuntimeError(
                "A claude_subscription model needs api_key_file with the "
                "token from `claude setup-token`."
            )
        check_host_proxy(port, endpoint)
    elif endpoint:
        check_host_model(model["name"], port, key, endpoint)
    else:
        check_host_model(model["name"], port, key)
    seen.add(signature)


def activate(
    lab: "Sandbox",
    target: dict[str, Any],
    mode: str,
    keys: dict[str, str | None],
    hosted: dict[str, Any] | None = None,
) -> None:
    lab.boot(target, resize=mode != "install")
    if mode == "install":
        lab.stage_source(target)
    if mode == "resume":
        lab.resume(target)
    else:
        model_keys = {role: key for role, key in keys.items() if role != "default"}
        extra: dict[str, Any] = {}
        if model_keys:
            extra["model_keys"] = model_keys
        if hosted:
            extra["hosted"] = hosted
        lab.manage(target, mode, key=keys.get("default"), **extra)
    lab.check_ready(target)
    if target.get("access"):
        lab.publish_access(target)


def print_apply_result(lab: "Sandbox", target: dict[str, Any], mode: str) -> None:
    name = lab.name.removeprefix("campo-")
    print(f"\nSandbox {name} is ready.")
    lab.urls()
    if not target.get("access"):
        print(
            "\nThese addresses are local to the sandbox host. For private LAN or "
            "Tailscale access,\n"
            "set up the Campo host default or specify access in the sandbox YAML.\n"
            "See docs/sandbox.md#open-a-sandbox-from-another-device."
        )
    print(f"\nGet sign-in details\n  ./campo sandbox credentials {name}")
    if mode == "install":
        print(
            f"\nImport a project from a local Git checkout\n"
            f"  ./campo sandbox repo add {name} my-app /path/to/checkout --ref HEAD"
        )
        if target.get("model"):
            print("Then in Paperclip, open Sandbox and assign a task to Campo Agent.")
    if target.get("board"):
        print(
            "\nUse the private Campo Board channel in Zulip after importing a repository. "
            "See docs/development-organization.md#discuss-a-decision."
        )


def fail_update(
    lab: "Sandbox",
    journal: dict[str, Any],
    error: BaseException,
    *,
    keep_failed: bool,
) -> NoReturn:
    """Save diagnostics, then restore the snapshot unless the operator keeps the failure."""
    evidence = diagnostics.collect(lab, journal, error)
    reason = diagnostics.failure_line(error, evidence)
    print(f"Update failed: {reason}\nDiagnostics saved in {evidence}", flush=True)
    name = lab.name.removeprefix("campo-")
    if keep_failed:
        raise RuntimeError(
            "The failed update was left in place for inspection. Run "
            f"`./campo sandbox recover {name}` to restore the previous sandbox."
        ) from error
    print("Restoring the previous sandbox.", flush=True)
    try:
        recover_snapshot(lab, journal["snapshot"])
    except UPGRADE_ERRORS as restore_error:
        raise RuntimeError(
            f"Update failed: {reason} Recovery also failed: {restore_error}. "
            f"Run sandbox recover to retry the restore. Diagnostics: {evidence}"
        ) from restore_error
    if journal["mode"] == "upgrade":
        diagnostics.remove_release(
            lab, journal["target"]["revision"], lab.read().get("revision")
        )
    raise RuntimeError(
        f"The previous sandbox was restored after the update failed: {reason} "
        f"Diagnostics: {evidence}"
    ) from error


def apply(
    lab: "Sandbox",
    file: Path,
    *,
    keep_failed: bool = False,
    shown: dict[str, Any] | None = None,
) -> None:
    desired = shown or sandbox_settings(lab, file)
    # Writable folders, including the vault, belong to one sandbox at a time.
    vault.require_mounts(
        vault.folders(desired, lab.state.parent), lab.state.parent, lab.name
    )
    # KVM, host tools, VM size and folders fail here in seconds instead of late
    # in a cold apply. Model routes are checked below by `preflight_models`.
    preflight.require(lab, desired)
    if desired.get("access"):
        access.directory(desired["access"])
    hosted = tool_preflight.check(desired)
    mode, proposed = operation(lab, desired)
    # Check before any journal, Runner VM, or snapshot mutation.
    update_idle.probe(lab, mode)
    clear_completed(lab)
    target: dict[str, Any] = pending_target(lab, mode, proposed, desired) | {
        "state_version": state.CURRENT,
        "project_tools": desired.get("project_tools", {}),
    }
    if target.get("internet_access"):
        print(
            "Internet access is on for this sandbox: agents can reach public sites and "
            "can send data out.\nSee docs/sandbox.md#let-agents-use-the-internet."
        )
    if mode in ("install", "upgrade"):
        lab.validate_revision(target["revision"])
        target["source"] = lab.release_source(target["revision"])
    keys = preflight_models(target) if mode != "resume" else {}
    journal: dict[str, Any] = {"mode": mode, "target": target}
    previous_snapshot = (
        lab.read().get("recovery_snapshot") if mode in SNAPSHOT_MODES else None
    )
    # A release apply retires the stateless Runner VM and recreates it at the end,
    # so check that it can before removing it.
    retiring = mode in ("install", "upgrade") and runner_vm.exists(lab)
    if retiring:
        runner_memory.require(lab, target)
    with runner_memory.report_removed(lab, retiring):
        # Stage and preflight the release before retiring the Runner VM. A disk
        # refusal must leave both the old sandbox and its Runner in place. The
        # builder and Runner can overlap; watch host memory on the next live upgrade.
        if mode in SNAPSHOT_MODES:
            upgrade.prepare_update(lab, target, journal)
        # Retire while the sandbox is still running so destroy can unregister the
        # Runner. A failed Runner stop therefore cannot strand a stopped sandbox.
        runner_memory.retire(lab, retiring)
        if mode in SNAPSHOT_MODES:
            snapshot_before_update(lab, target, journal)
        else:
            settings.atomic_json(lab.pending, journal)
        try:
            if previous_snapshot:
                delete_old_snapshot(lab, previous_snapshot)
            activate(lab, target, mode, keys, hosted)
        except UPGRADE_ERRORS as error:
            if mode not in SNAPSHOT_MODES:
                raise
            fail_update(lab, journal, error, keep_failed=keep_failed)
        settings.atomic_json(lab.pending, journal | {"publish_ready": True})
        state.backup(lab.state)
        settings.atomic_json(lab.state, target)
        lab.pending.unlink()
        tidy.after_apply(lab, target, journal.get("bundle"))
        print_apply_result(lab, target, mode)
    runner_memory.restore(lab, target)


def clear_completed(lab: "Sandbox") -> None:
    # A process can exit after the atomic state publish but before journal removal.
    if lab.state.exists() and lab.pending.exists():
        pending = json.loads(lab.pending.read_text())
        if pending.get("publish_ready") and pending["target"] == lab.read():
            lab.pending.unlink()


def recover_snapshot(lab: "Sandbox", tag: str) -> None:
    old = lab.read()
    raw = lab.read_raw()
    if lab.instance_status() == "Running":
        # A restore cancels live runs and proceeds even if Paperclip does
        # not answer; work written since the snapshot is discarded.
        print(
            "Restoring the previous snapshot. Live Paperclip runs are "
            "cancelled and work since the snapshot is discarded.",
            flush=True,
        )
        shutdown_for_restore(lab)
    lab.run("snapshot", "apply", lab.name, "--tag", snapshot_tag(tag))
    # Boot replays the guest's saved container start order before checking ports.
    lab.boot(old, resize=True)
    lab.resume(old)
    lab.check_ready(old, restoring=True)
    if old.get("access"):
        lab.publish_access(old)
    # A recovery is not an apply: keep the saved layout until one succeeds.
    settings.atomic_json(lab.state, raw | {"recovery_snapshot": tag})
    lab.pending.unlink()


def recover(lab: "Sandbox") -> None:
    clear_completed(lab)
    if not lab.state.exists() or not lab.pending.exists():
        raise RuntimeError("No interrupted update to recover.")
    pending = json.loads(lab.pending.read_text())
    if pending["mode"] not in SNAPSHOT_MODES:
        raise RuntimeError(
            "This was not an upgrade. Retry apply with the reviewed YAML."
        )
    if not pending.get("snapshot"):
        raise RuntimeError(
            "Use the Campo version that started this upgrade to restore its backup."
        )
    recover_snapshot(lab, pending["snapshot"])
    lab.urls()
