"""Journal sandbox changes independently of the VM and its last applied record."""

import difflib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sandbox import settings
from sandbox.health import check_host_model, endpoint_key

if TYPE_CHECKING:
    from sandbox.cli import Sandbox


def review(lab: "Sandbox", file: Path | None) -> None:
    before = (
        settings.document(settings.applied(lab.read())) if lab.state.exists() else ""
    )
    if file is None:
        if not before:
            raise RuntimeError("No applied configuration; review a YAML file first.")
        print(before, end="")
        return
    after = settings.document(settings.load(file.absolute()))
    delta = "".join(
        difflib.unified_diff(
            before.splitlines(True),
            after.splitlines(True),
            fromfile="applied",
            tofile="proposed",
        )
    )
    print(
        delta or "No YAML settings changed (apply also checks the private key file).",
        end="" if delta else "\n",
    )


def receipt(path: Path | None, action: str) -> dict[str, Any]:
    if path is None:
        raise RuntimeError(
            f"Supply a private --{action}-receipt JSON file; see docs/operations.md."
        )
    if path.stat().st_mode & 0o077:
        raise RuntimeError("Receipt file must not be accessible to group or others.")
    try:
        data = json.loads(path.read_text())
    except ValueError:
        raise RuntimeError("Receipt must be a JSON object") from None
    required = (
        ("verified", "restore_tested")
        if action == "backup"
        else ("native_restore_complete",)
    )
    if (
        not isinstance(data, dict)
        or set(data) != {"id", *required}
        or not isinstance(data.get("id"), str)
        or not data["id"].strip()
        or any(data[key] is not True for key in required)
    ):
        raise RuntimeError(f"Incomplete {action} receipt. See docs/operations.md.")
    return data


def operation(lab: "Sandbox", desired: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if not lab.state.is_file():
        if lab.instance_status() is not None and not lab.pending.exists():
            raise RuntimeError(
                "A Lima VM already exists without Campo state; refusing to adopt it."
            )
        return "install", lab.new_record(desired)
    old = lab.read()
    previous = settings.applied(old)
    for field in ("disk_gib", "base"):
        if previous["vm"][field] != desired["vm"][field]:
            raise RuntimeError(
                f"vm.{field} is fixed at creation; this VM will not be replaced."
            )
    if bool(previous["model"]) != bool(desired["model"]):
        raise RuntimeError(
            "Adding or removing the agent changes the deployment topology; use a separate sandbox."
        )
    if previous["revision"] != desired["revision"]:
        mode = "upgrade"
    elif old.get("source"):
        mode = "model" if desired["model"] else "resume"
    elif previous["model"] != desired["model"]:
        raise RuntimeError(
            "Upgrade this legacy VM to a release supporting YAML apply before changing its model."
        )
    else:
        mode = "resume"
    return mode, old | desired


def dependency_bundle(lab: "Sandbox", revision: str, mode: str) -> Path | None:
    if mode != "upgrade":
        return None
    bundle = lab.state.parent / "bundles" / f"{revision}.tar"
    if not bundle.is_file():
        raise RuntimeError(
            f"Missing offline dependency bundle {bundle}. Build it outside this VM; see docs/sandbox.md."
        )
    return bundle


def pending_target(
    lab: "Sandbox", mode: str, target: dict[str, Any], desired: dict[str, Any]
) -> dict[str, Any]:
    if lab.pending.exists():
        pending = json.loads(lab.pending.read_text())
        if pending["mode"] in ("upgrade", "recover"):
            raise RuntimeError(
                "An upgrade or recovery may have changed data. Use sandbox recover with a native restore receipt."
            )
        if pending["mode"] == "install":
            if settings.applied(pending["target"]) != desired:
                raise RuntimeError(
                    "Finish the initial apply with the original YAML, or destroy the incomplete VM explicitly."
                )
            target = pending["target"]
        elif mode == "upgrade":
            raise RuntimeError(
                "Finish or revert the outstanding model/VM apply before upgrading."
            )
    return target


def apply(lab: "Sandbox", file: Path, backup: Path | None) -> None:
    desired = settings.load(file.absolute())
    clear_completed(lab)
    mode, proposed = operation(lab, desired)
    target = pending_target(lab, mode, proposed, desired)
    if mode in ("install", "upgrade"):
        lab.validate_revision(target["revision"])
        target["source"] = lab.release_source(target["revision"])
    attestation = receipt(backup, "backup") if mode == "upgrade" else None
    bundle = dependency_bundle(lab, target["revision"], mode)
    model = desired["model"]
    key = endpoint_key(model) if model and mode != "resume" else None
    if model and mode != "resume":
        check_host_model(model["name"], model["port"], key)
    transaction = uuid4().hex if mode == "upgrade" else None
    # Validate dependencies before crossing the migration boundary. A staging error
    # must not require the operator to perform (or attest to) a database restore.
    if bundle is not None:
        lab.boot(lab.read())
        lab.stage_source(target)
        lab.upload_bundle(target, bundle)
        lab.manage(target, "preflight")
    journal = {
        "mode": mode,
        "target": target,
        "transaction": transaction,
        "backup_id": attestation["id"] if attestation else None,
    }
    settings.atomic_json(lab.pending, journal)
    lab.boot(target, resize=mode != "install")
    if mode in ("install", "upgrade"):
        lab.stage_source(target)

    if mode == "resume":
        lab.resume(target)
    else:
        lab.manage(
            target, mode, key=key, attestation=attestation, transaction=transaction
        )
    lab.check_ready(target)
    settings.atomic_json(lab.pending, journal | {"publish_ready": True})
    settings.atomic_json(lab.state, target)
    lab.pending.unlink()
    lab.urls()


def clear_completed(lab: "Sandbox") -> None:
    # A process can exit after the atomic state publish but before journal removal.
    if lab.state.exists() and lab.pending.exists():
        pending = json.loads(lab.pending.read_text())
        if pending.get("publish_ready") and pending["target"] == lab.read():
            lab.pending.unlink()


def recover(lab: "Sandbox", restore: Path | None) -> None:
    clear_completed(lab)
    if not lab.state.exists() or not lab.pending.exists():
        raise RuntimeError("No interrupted upgrade to recover.")
    pending = json.loads(lab.pending.read_text())
    if pending["mode"] not in ("upgrade", "recover"):
        raise RuntimeError(
            "This was not an upgrade. Retry apply with the reviewed YAML."
        )
    old = lab.read()
    target = pending["target"]
    attestation = receipt(restore, "restore")
    if attestation["id"] != pending["backup_id"]:
        raise RuntimeError(
            "Restore receipt must identify the backup selected for this upgrade."
        )
    lab.boot(old, resize=True)
    lab.stage_source(target)
    lab.manage(
        target, "recover", attestation=attestation, transaction=pending["transaction"]
    )
    lab.check_ready(old)
    lab.pending.unlink()
    lab.urls()
