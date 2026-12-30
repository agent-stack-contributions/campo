"""Render and operate the optional host-side platform feedback bridge."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from control_plane.common.constants import CheckResult
from control_plane.common.yaml_io import atomic_write_json, atomic_write_text
from control_plane.host.feedback.config import (
    FeedbackRuntimeConfig,
    feedback_allowed,
)
from control_plane.host.feedback.security import FeedbackError
from control_plane.host.feedback.service import FeedbackService
from control_plane.host.feedback.tenants import tenant_denylist
from control_plane.systemd import ServiceSpec, render_service

if TYPE_CHECKING:
    from control_plane.host.config import HostConfig


def _python_executable(repo_root: Path) -> str:
    venv_python = repo_root / ".venv" / "bin" / "python"
    if venv_python.is_file():
        return str(venv_python)
    return sys.executable or "/usr/bin/python3"


_CAPABILITY_ENV = "CAMPO_FEEDBACK_CAPABILITY"


def _capability_token(config: HostConfig, profile_id: str) -> str:
    """Create or reuse one private per-profile capability, never its hash input."""
    path = config.state_dir / "hermes" / profile_id / "gateway.env"
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    if path.is_symlink():
        raise ValueError("feedback capability file must not be a symlink")
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        # Match the normal profile render so direct asset rendering is safe too.
        raw = f"API_SERVER_KEY={secrets.token_urlsafe(32)}\n"
    except OSError as error:
        raise ValueError("feedback capability file could not be read") from error
    values = [
        line.split("=", 1)[1].strip()
        for line in raw.splitlines()
        if line.startswith(f"{_CAPABILITY_ENV}=")
    ]
    if len(values) > 1 or any(
        not value or any(ch.isspace() for ch in value) for value in values
    ):
        raise ValueError("feedback capability file is invalid")
    if values:
        if (path.stat().st_mode & 0o777) != 0o600:
            atomic_write_text(path, raw, mode=0o600)
        return values[0]
    token = secrets.token_urlsafe(32)
    separator = "" if not raw or raw.endswith("\n") else "\n"
    atomic_write_text(
        path, raw + separator + f"{_CAPABILITY_ENV}={token}\n", mode=0o600
    )
    return token


def feedback_capability_hashes(config: HostConfig) -> dict[str, str]:
    """Return only hashes for the host-side capability verifier."""
    hashes: dict[str, str] = {}
    for profile in config.hermes.profiles:
        if not feedback_allowed(config.feedback, profile):
            continue
        token = _capability_token(config, profile.id)
        hashes[profile.id] = hashlib.sha256(token.encode("utf-8")).hexdigest()
    if not hashes:
        raise ValueError("feedback must select at least one configured profile")
    return hashes


def feedback_runtime_path(config: HostConfig) -> Path:
    return config.state_dir / "feedback" / "runtime.json"


def feedback_service_name(host_name: str) -> str:
    return f"campo-feedback-{host_name}.service"


def feedback_runtime_manifest(config: HostConfig) -> dict[str, Any]:
    """Build a secret-free manifest; the PAT remains only at token_file."""
    feedback = config.feedback
    denylist = tenant_denylist(config)
    allowed = {
        profile.id: profile.role
        for profile in config.hermes.profiles
        if feedback_allowed(feedback, profile)
    }
    if not allowed:
        raise ValueError("feedback must select at least one configured profile")
    # Resolve the scanner on the apply PATH when possible. The service uses this
    # absolute path instead of inheriting a different systemd user PATH.
    gitleaks_executable = shutil.which("gitleaks")
    gitleaks_executable = (
        str(Path(gitleaks_executable).resolve()) if gitleaks_executable else "gitleaks"
    )
    return {
        "repository": feedback.repository,
        "token_file": str(feedback.token_file),
        "mode": feedback.mode,
        "api_url": feedback.api_url,
        "daily_limit": feedback.daily_limit,
        "listen_host": feedback.listen_host,
        "port": feedback.port,
        "allowed_profiles": allowed,
        "capability_hashes": feedback_capability_hashes(config),
        "denylist": {
            "names": list(denylist.names),
            "hostnames": list(denylist.hostnames),
            "addresses": list(denylist.addresses),
        },
        "state_dir": str(config.state_dir / "feedback"),
        "gitleaks_executable": gitleaks_executable,
    }


def feedback_service_unit(config: HostConfig, repo_root: Path) -> str:
    """Render a persistent user service that alone can read the GitHub PAT."""
    argv = [
        _python_executable(repo_root),
        "-m",
        "control_plane.host.feedback",
        "serve",
        "--runtime",
        str(feedback_runtime_path(config)),
    ]
    return render_service(
        ServiceSpec(
            description=f"Sanitized Campo platform feedback bridge ({config.name})",
            service_type="simple",
            after=("network-online.target",),
            working_directory=repo_root,
            exec_start=shlex.join(argv),
            restart="on-failure",
            restart_sec=5,
            umask="0077",
            no_new_privileges="true",
            private_tmp="true",
            wanted_by="default.target",
        )
    )


def render_feedback_assets(
    config: HostConfig,
    unit_dir: Path,
    repo_root: Path,
) -> tuple[list[str], Path | None]:
    """Write the private manifest and host systemd unit when feedback is enabled."""
    if not config.feedback.enabled:
        # Keep the old unit and manifest for the live apply to disable. Render-only
        # must not make that stop step undiscoverable; state and drafts stay intact.
        return [], None
    manifest = feedback_runtime_path(config)
    atomic_write_json(manifest, feedback_runtime_manifest(config), mode=0o600)
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit_name = feedback_service_name(config.name)
    (unit_dir / unit_name).write_text(
        feedback_service_unit(config, repo_root), encoding="utf-8"
    )
    return [unit_name], manifest


def doctor_feedback(config: HostConfig) -> CheckResult:
    """Check the scanner path recorded for the host feedback service."""
    gitleaks_bin = shutil.which("gitleaks")
    gitleaks_ok = bool(gitleaks_bin)
    gitleaks_detail = gitleaks_bin or "not found on PATH"
    runtime_path = feedback_runtime_path(config)
    if runtime_path.is_file():
        try:
            runtime = FeedbackRuntimeConfig.from_manifest(runtime_path)
        except (OSError, ValueError):
            pass
        else:
            configured = runtime.gitleaks_executable
            if Path(configured).is_absolute():
                # Apply records the scanner resolved on its own PATH. Check
                # that exact executable rather than a different shell PATH.
                gitleaks_bin = configured
                gitleaks_ok = Path(configured).is_file() and os.access(
                    configured, os.X_OK
                )
                gitleaks_detail = (
                    configured if gitleaks_ok else f"not executable: {configured}"
                )
            else:
                gitleaks_bin = shutil.which(configured)
                gitleaks_ok = bool(gitleaks_bin)
                gitleaks_detail = gitleaks_bin or f"{configured} not found on PATH"
    return CheckResult(
        "feedback",
        "gitleaks binary",
        gitleaks_ok,
        gitleaks_detail,
        ""
        if gitleaks_ok
        else (
            "Install gitleaks and re-run campo host apply so the service "
            "uses its resolved scanner path; reports fail closed until then."
        ),
    )


def disable_feedback_assets(rendered: dict[str, Any]) -> str | None:
    """Disable a stale feedback unit before its rendered files are removed."""
    units = rendered.get("feedback_units_to_disable", [])
    systemctl = shutil.which("systemctl") if units else None
    if units and systemctl is None:
        raise RuntimeError("Required executable `systemctl` was not found on PATH.")
    if systemctl is not None:
        for unit in units:
            subprocess.run(  # noqa: S603 -- fixed systemctl command
                [systemctl, "--user", "disable", "--now", unit], check=True
            )
    for key in ("feedback_unit_path", "feedback_runtime_path"):
        value = rendered.get(key)
        if value:
            Path(value).unlink(missing_ok=True)
    return systemctl


def render_feedback_state(
    config: HostConfig,
    unit_dir: Path,
    repo_root: Path,
) -> dict[str, Any]:
    """Render feedback assets and retain enough state for a later live apply."""
    unit_name = feedback_service_name(config.name)
    unit_existed = (unit_dir / unit_name).exists() or (
        unit_dir / unit_name
    ).is_symlink()
    units, runtime = render_feedback_assets(config, unit_dir, repo_root)
    return {
        "feedback_units": units,
        "feedback_units_to_disable": (
            [unit_name] if not config.feedback.enabled and unit_existed else []
        ),
        "feedback_unit_path": (
            str(unit_dir / unit_name) if not config.feedback.enabled else None
        ),
        "feedback_runtime_path": (
            str(feedback_runtime_path(config)) if not config.feedback.enabled else None
        ),
        "feedback_runtime": str(runtime) if runtime else None,
    }


def _service(runtime: Path) -> FeedbackService:
    return FeedbackService(FeedbackRuntimeConfig.from_manifest(runtime))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="action", required=True)
    for action in (
        "serve",
        "review",
        "publish",
        "discard",
        "resolve",
        "clear-discarded",
    ):
        command = subparsers.add_parser(action)
        command.add_argument("--runtime", type=Path, required=True)
        if action == "review":
            view = command.add_mutually_exclusive_group()
            view.add_argument("--show", metavar="REVIEW_ID")
            view.add_argument(
                "--status", choices=("queued", "unknown", "discarded"), default="queued"
            )
        if action == "resolve":
            outcome = command.add_mutually_exclusive_group(required=True)
            outcome.add_argument("--issue-number", type=int)
            outcome.add_argument("--not-created", action="store_true")
        if action in {"publish", "discard", "resolve", "clear-discarded"}:
            command.add_argument("--review-id", required=True)
        if action in {"publish", "resolve", "clear-discarded"}:
            command.add_argument("--confirm", choices=("CONFIRM",), required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Serve the bridge or perform an explicit local operator action."""
    args = _parser().parse_args(argv)
    try:
        if args.action == "serve":
            from control_plane.host.feedback.http import serve

            serve(FeedbackRuntimeConfig.from_manifest(args.runtime))
            return 0
        service = _service(args.runtime)
        if args.action == "review":
            if args.show:
                review = service.read_review(args.show)
                print(json.dumps(review, indent=2, sort_keys=True))
            else:
                print(json.dumps(service.review_ids(args.status), indent=2))
            return 0
        if args.action == "resolve":
            status = service.store.resolve_unknown(
                args.review_id, args.issue_number, service.clock()
            )
            print(json.dumps({"status": status, "review_id": args.review_id}))
            return 0
        if args.action == "clear-discarded":
            service.store.clear_discarded(args.review_id)
            print(json.dumps({"status": "cleared", "review_id": args.review_id}))
            return 0
        if args.action == "discard":
            result = service.discard_review(args.review_id)
            print(json.dumps(result, sort_keys=True))
            return 0 if result.get("status") == "discarded" else 1
        result = service.publish_review(
            args.review_id, confirmed=args.confirm == "CONFIRM"
        )
        print(json.dumps(result, sort_keys=True))
        if result.get("status") == "published":
            return 0
        if result.get("status") == "outcome_unknown":
            return 5
        return 1
    except (OSError, ValueError, FeedbackError) as error:
        print(f"feedback: {error}", file=sys.stderr)
        return 2
