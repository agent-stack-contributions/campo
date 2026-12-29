"""`./campo deploy-access`: list targets, check one, or deploy it.

Every answer is JSON on stdout. Exit codes: 0 done or allowed; 3 not allowed, held or
unknown, so nothing changed; 1 the deploy was attempted and failed or is unconfirmed;
2 the request itself was wrong.
"""

import argparse
import json
import sys
import uuid
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from control_plane.common.constants import xdg_state_dir
from control_plane.common.yaml_io import atomic_write_json
from control_plane.deploy_access.kubernetes import IMAGE, Kubernetes
from control_plane.deploy_access.protocol import (
    CAPABILITIES,
    Answer,
    Check,
    DeployProvider,
    ProviderError,
)

FAILED, NOT_ALLOWED = 1, 3
RELEASE_NOTE = "not granted by permissions; the team decides each release"


def _report(provider: DeployProvider, environment: str, target: str) -> dict[str, Any]:
    checks = {
        name: asdict(provider.check(environment, target, name)) for name in CAPABILITIES
    }
    return {"target": target, "capabilities": checks}


def _overview(provider: DeployProvider, environment: str) -> dict[str, Any]:
    return {
        "environment": environment,
        "identity": provider.identity(),
        "release_decision": RELEASE_NOTE,
    }


def _deploy(
    provider: DeployProvider, args: argparse.Namespace
) -> tuple[int, dict[str, Any]]:
    """Ask again now, then deploy. A receipt is on disk before anything changes."""
    directory: Path = args.receipts or xdg_state_dir("deploy-access", "receipts")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    started = datetime.now(UTC)
    path = directory / f"{started:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}.json"
    receipt: dict[str, Any] = {
        **_overview(provider, args.environment),
        "release_decision": args.release_decision,
        "target": args.target,
        "images": args.image,
        "time": started.isoformat(),
        "receipt": str(path),
    }

    def finish(result: str, code: int, check: Check) -> tuple[int, dict[str, Any]]:
        receipt.update(result=result, check=asdict(check))
        atomic_write_json(path, receipt)
        return code, receipt

    check = provider.check(args.environment, args.target, "deploy")
    if check.answer is not Answer.ALLOWED:
        return finish("refused", NOT_ALLOWED, check)
    try:
        held = provider.hold(args.environment, args.target)
    except ProviderError as error:  # can't see whether there is a hold
        return finish("refused", NOT_ALLOWED, error.check)
    if held:
        return finish("held", NOT_ALLOWED, Check("deploy", Answer.DENIED, held))
    atomic_write_json(path, {**receipt, "result": "started", "check": asdict(check)})
    outcome = provider.deploy(args.environment, args.target, args.image)
    result = {
        Answer.ALLOWED: "accepted",
        Answer.DENIED: "denied",
        Answer.UNKNOWN: "unconfirmed",
    }[outcome.answer]
    return finish(result, 0 if outcome.answer is Answer.ALLOWED else FAILED, outcome)


def run(provider: DeployProvider, args: argparse.Namespace) -> tuple[int, Any]:
    if args.action == "deploy":
        return _deploy(provider, args)
    overview = _overview(provider, args.environment)
    if args.action == "check":
        report = _report(provider, args.environment, args.target)
        allowed = report["capabilities"]["deploy"]["answer"] == Answer.ALLOWED
        return 0 if allowed else NOT_ALLOWED, {**overview, **report}
    try:
        targets = provider.list_targets(args.environment)
    except ProviderError as error:
        return NOT_ALLOWED, {**overview, "discovery": asdict(error.check)}
    overview["targets"] = [
        _report(provider, args.environment, name) for name in targets
    ]
    return 0, overview


def _image(value: str) -> str:
    """Reject a bad value before a receipt says the deploy started."""
    if not IMAGE.fullmatch(value):
        raise argparse.ArgumentTypeError("expected container=registry/name:tag")
    return value


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--environment", required=True, help="Kubernetes namespace")
    common.add_argument(
        "--kubeconfig",
        type=Path,
        help="the workload identity's own file (default: the pod's service account)",
    )
    common.add_argument("--context", help="context inside the kubeconfig")
    parser = argparse.ArgumentParser(
        prog="campo deploy-access",
        description="Show what this identity may deploy, and deploy within that.",
    )
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list", parents=[common], help="discover targets")
    check = actions.add_parser("check", parents=[common], help="check one target")
    deploy = actions.add_parser("deploy", parents=[common], help="recheck and deploy")
    for action in (check, deploy):
        action.add_argument("--target", required=True, help="Deployment name")
    deploy.add_argument(
        "--image",
        action="append",
        required=True,
        type=_image,
        metavar="CONTAINER=IMAGE",
    )
    deploy.add_argument(
        "--release-decision",
        required=True,
        help="where the team decided to release, for example a task ID",
    )
    deploy.add_argument("--receipts", type=Path, help="private receipt directory")
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.action == "deploy" and not args.release_decision.strip():
        parser.error("--release-decision must not be empty")
    try:
        code, report = run(Kubernetes(args.kubeconfig, args.context), args)
    except ValueError as error:
        parser.error(str(error))
    except OSError as error:  # a receipt that couldn't be written, maybe after deploy
        sys.exit(f"deploy-access: {error}")
    print(json.dumps(report, indent=2))
    sys.exit(code)
