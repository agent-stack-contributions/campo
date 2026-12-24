"""Check a sandbox's setup without applying configuration (`campo sandbox doctor`).

Doctor reads the saved team policy and probes the same expectations apply sets up: each
role's Forgejo access, the Paperclip review gate and the check environment. When the
sandbox's `delivery:` block enables the delivery reconciler, it also checks the
reconciler timer and its environment file. It reads the standing lead credential
status written by the guest access timer without reading the lead token.

Doctor signs in as the Paperclip owner (creating a server-side session) to read project
and agent state. The file-folder checks try to write and remove a probe file. Other
probes read state or make requests the server refuses before anything changes. The
mutating recovery drills (a duplicate review after a timeout, apply while the primary
model is down, recovery from a rejected sync proposal) run in the disposable test suite
(`tests/test_recovery_drills.py`), not here.

Exit code 0: every check passed. Exit code 1: at least one failed; each failure names
the service, the role or object, the capability and the fix.
"""

import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from control_plane.git_access import check
from control_plane.sandbox import (
    delivery,
    doctor_compute,
    doctor_experiments,
    doctor_mounts,
    doctor_resources,
    file_checks,
    merger,
    organization,
    sync_review,
    team,
    worker_files,
)
from control_plane.sandbox.access_check import doctor_result
from control_plane.sandbox.doctor_checks import (
    disk_results,
    network_results,
    run_timeout_results,
)
from control_plane.sandbox.doctor_models import model_results
from control_plane.sandbox.doctor_result import Result as Result
from control_plane.sandbox.doctor_tools import tool_results
from control_plane.sandbox.guest_network import SPLIT_MARKER
from control_plane.sandbox.release import ROOT
from control_plane.sandbox.services import Api, ApiError, container, docker

ACCESS_FIXES = {
    "credential": "Re-enroll the role: run `./campo sandbox repo add NAME ALIAS PATH` "
    "again, or restore the role's token in its Hermes profile.",
    "comment": "Re-enroll the role so its token gets the write:issue scope.",
    "read": "Check that the role's team has read access to the repository.",
    "push-branch": "Give the developer team write access to the repository code.",
    "push-refused": "Remove code write access from this role's team.",
    "admin-refused": "Remove administrator rights from this role's account.",
    "push-main-refused": "Protect main so only the owner can push to it.",
    "merge-refused": "Limit the merge allowlist on main to the owner.",
    "approve-own-pr-refused": "Require a different account to approve a pull request.",
    "branch-protection": "Protect main in the repository settings.",
}
DEFAULT_DOCKER_HOST = "unix:///var/run/docker.sock"
CHECK_IMAGE_PIN = "config/catalog/check-image.yml"
UNBUILT = "unbuilt"


def access_results(
    origin: str,
    repository: str,
    roles: dict[str, tuple[str | None, str | None]],
    connect: Callable[[str, str], check.Call] | None = None,
) -> list[Result]:
    """Run the shared access check and report each role as one pass or its failures."""
    findings = check.check_roles(origin, repository, roles, connect or check.client)
    results = []
    for role in roles:
        own = [item for item in findings if item.role == role]
        if not own:
            results.append(
                Result("forgejo", f"role={role}", True, "allowed and refused actions")
            )
        results += [
            Result(
                "forgejo",
                f"role={role} capability={item.capability}",
                False,
                item.detail,
                ACCESS_FIXES.get(item.capability, "Re-enroll the role."),
            )
            for item in own
        ]
    return results


def review_gate_results(
    project: dict[str, Any],
    agents: Sequence[dict[str, Any]],
    merge_rules: dict[str, Any] | None,
    owner: str = "owner",
    *,
    autonomous_merge: bool = False,
) -> list[Result]:
    """Check Paperclip's review gate and who may merge on Forgejo."""
    live = [row for row in agents if row.get("status") != "terminated"]
    lead = project.get("leadAgentId")
    results = []
    if lead and any(row["id"] == lead for row in live):
        results.append(Result("paperclip", "project lead", True, "assigned"))
    else:
        results.append(
            Result(
                "paperclip",
                "project lead",
                False,
                "the project has no active lead agent",
                "Assign an active agent as the project lead in Paperclip.",
            )
        )
    reviewers = [row for row in live if row["id"] != lead]
    if reviewers:
        results.append(
            Result("paperclip", "reviewer", True, f"{len(reviewers)} independent")
        )
    else:
        results.append(
            Result(
                "paperclip",
                "reviewer",
                False,
                "no active agent besides the lead can review; `in_review` returns 422",
                "Hire a reviewer (Quality or Architecture) in Paperclip.",
            )
        )
    if merge_rules is None:
        return results
    users = [owner, organization.MERGER] if autonomous_merge else [owner]
    # Forgejo may list the accounts in either order; only membership matters.
    actual = merge_rules | {
        "merge_whitelist_usernames": sorted(merge_rules["merge_whitelist_usernames"])
    }
    expected = {
        "enable_merge_whitelist": True,
        "merge_whitelist_usernames": sorted(users),
        "merge_whitelist_teams": [],
    }
    allowed = " and ".join(users)
    if actual == expected:
        results.append(
            Result("forgejo", "main merge allowlist", True, allowed + " only")
        )
    else:
        results.append(
            Result(
                "forgejo",
                "main merge allowlist",
                False,
                f"expected only {allowed} to merge, found {merge_rules}",
                "Run `./campo sandbox apply NAME FILE` to restore the allowlist.",
            )
        )
    return results


def docker_host_results(runner: str | None, workers: str | None) -> list[Result]:
    """The Runner trusts its Docker host. Workers must never share it."""
    if not runner or runner == "-":
        return [
            Result(
                "check-environment",
                "runner docker host",
                True,
                "the Runner's Docker host is not known to doctor, so separation from "
                "the workers is unchecked",
                "Set CAMPO_RUNNER_DOCKER_HOST to the Runner's Docker host where doctor "
                "runs, or confirm in the Runner's config that it isn't the workers' host.",
                skipped=True,
            )
        ]
    worker_host = workers or DEFAULT_DOCKER_HOST
    if runner.rstrip("/") == worker_host.rstrip("/"):
        return [
            Result(
                "check-environment",
                "runner docker host",
                False,
                f"the Runner and the workers share the Docker host {runner}",
                "Give the Runner its own Docker host (CAMPO_RUNNER_DOCKER_HOST); "
                "a worker-owned host can reach the Runner's secrets.",
            )
        ]
    return [
        Result("check-environment", "runner docker host", True, "separate from workers")
    ]


def pinned_image(root: Path) -> str | None:
    """The check image ID recorded in the pin, or None when it has no build yet."""
    path = root / CHECK_IMAGE_PIN
    if not path.is_file():
        return None
    match = re.search(r"^  image_id: (\S+)$", path.read_text(), re.M)
    return match.group(1) if match and match.group(1) != UNBUILT else None


def check_image_results(
    root: Path,
    inspect: Callable[[str], None] | None = None,
    docker_host: str | None = None,
) -> list[Result]:
    """Check the pinned check image on the Runner VM's Docker host.

    Checks run in the separate Runner VM, whose Docker daemon loads the
    pinned image at boot, so probing the sandbox's own Docker host reports
    a healthy Runner as missing. When the Runner's host is known, inspect
    the image there; when it is not, skip rather than probe the wrong
    host. Doctor doesn't build the image.
    """
    if not (root / CHECK_IMAGE_PIN).is_file():
        return [
            Result(
                "check-environment",
                "check image",
                True,
                f"no {CHECK_IMAGE_PIN} in this revision, so image readiness is unchecked",
                f"Add {CHECK_IMAGE_PIN} with a pinned check image ID to enable this check.",
                skipped=True,
            )
        ]
    image = pinned_image(root)
    if image is None:
        return [
            Result(
                "check-environment",
                "check image",
                False,
                f"{CHECK_IMAGE_PIN} has no built image",
                "Build it with components/build/build.sh check TAG and "
                "record the image ID in the pin.",
            )
        ]
    if not docker_host or docker_host == "-":
        return [
            Result(
                "check-environment",
                "check image",
                True,
                "the Runner's Docker host is not known to doctor, so the check "
                "image on the Runner VM is unchecked",
                "Set CAMPO_RUNNER_DOCKER_HOST to the Runner's Docker host where "
                "doctor runs, or confirm the Runner VM loaded the pinned image.",
                skipped=True,
            )
        ]

    def inspect_on_runner(value: str) -> None:
        docker("-H", docker_host, "image", "inspect", value)

    try:
        (inspect or inspect_on_runner)(image)
    except (RuntimeError, OSError) as error:
        return [
            Result(
                "check-environment",
                "check image",
                False,
                f"{image} is not reachable on the Runner's Docker host "
                f"{docker_host} ({error})",
                "Load or pull the pinned image on the Runner VM's Docker host, "
                "or recreate the Runner VM with `campo sandbox runner create` "
                "so it loads the pinned image again.",
            )
        ]
    return [Result("check-environment", "check image", True, image)]


def timer_state(timer: str) -> str:
    """The guest systemd state of one timer, or "" when doctor can't read it.

    `systemctl show --value --property ActiveState` prints the state and exits 0
    for every unit, unlike `is-active`, which exits non-zero for anything but
    `active`. Reading the state this way is what lets doctor tell a stopped or
    failed timer from an unreadable one, so a down reconciler fails the check
    instead of reporting a `systemd could not report` skip.
    """
    from control_plane.sandbox import install

    try:
        return install.run(
            "systemctl",
            "show",
            "--value",
            "--property",
            "ActiveState",
            timer,
            capture=True,
        ).strip()
    except subprocess.CalledProcessError as error:
        # `show` should exit 0 even for a stopped or unknown unit, but a systemd
        # that fails anyway still prints the state on stdout -- keep it rather
        # than turning a real "inactive" back into an unreadable skip.
        output = error.stdout
        return output.strip() if isinstance(output, str) else ""
    except OSError:
        return ""


def delivery_results(
    private: Path,
    conf: object,
    active: Callable[[str], str] = timer_state,
) -> list[Result]:
    """Check the delivery reconciler only when the sandbox enables it.

    A `delivery:` block turns the reconciler on unless it says `enabled: false`
    (`delivery.parse` defaults it to true), so an absent or disabled block prints
    `SKIP` rather than demanding a timer an operator never asked for. `conf` is the
    raw block the guest forwarded, so doctor treats a non-mapping value the same as
    an absent one rather than raising. The service reads its Paperclip and Forgejo
    credentials from one mode-600 environment file under `private/delivery`, so a
    missing or readable file fails here.
    """
    if not isinstance(conf, dict) or not conf or not conf.get("enabled", True):
        return [
            Result(
                "delivery",
                "reconciler",
                True,
                "this sandbox's delivery block is absent or disabled",
                "Add an `enabled: true` delivery block to the sandbox config and "
                "apply it.",
                skipped=True,
            )
        ]
    results: list[Result] = []
    state = active(delivery.TIMER)
    if not state:
        results.append(
            Result(
                "delivery",
                f"timer {delivery.TIMER}",
                True,
                "systemd could not report the timer's state",
                f"Run `systemctl show --value --property ActiveState "
                f"{delivery.TIMER}` in the sandbox, or "
                "`./campo sandbox apply NAME FILE` to reinstall the reconciler timer.",
                skipped=True,
            )
        )
    elif state == "active":
        results.append(Result("delivery", f"timer {delivery.TIMER}", True, "active"))
    else:
        results.append(
            Result(
                "delivery",
                f"timer {delivery.TIMER}",
                False,
                f"the timer is {state}, not active",
                "Run `./campo sandbox apply NAME FILE` to reinstall and start the "
                "reconciler timer.",
            )
        )
    subject = f"environment private/{delivery.DIRECTORY}/{delivery.ENVIRONMENT}"
    path = private / delivery.DIRECTORY / delivery.ENVIRONMENT
    if not path.is_file():
        results.append(
            Result(
                "delivery",
                subject,
                False,
                "the reconciler's environment file is missing",
                "Run `./campo sandbox apply NAME FILE` so the reconciler writes its "
                "mode-600 environment file.",
            )
        )
    else:
        mode = path.stat().st_mode & 0o777
        if mode == 0o600:
            results.append(Result("delivery", subject, True, "mode 0600"))
        else:
            readable = " (readable by group or other)" if mode & 0o077 else ""
            results.append(
                Result(
                    "delivery",
                    subject,
                    False,
                    f"mode is {mode:04o}, expected 0600{readable}",
                    "Re-run `./campo sandbox apply NAME FILE`, which rewrites the "
                    "environment file with mode 600.",
                )
            )
    return results


def render(results: Sequence[Result]) -> str:
    lines = [str(item) for item in results]
    failed = sum(not item.ok for item in results)
    skipped = sum(item.skipped for item in results)
    note = f" ({skipped} skipped)" if skipped else ""
    lines.append(
        f"doctor: {failed} of {len(results)} checks failed{note}"
        if failed
        else f"doctor: all {len(results) - skipped} checks passed{note}"
    )
    return "\n".join(lines)


def forge_origin() -> str:
    """Resolve Forgejo's published loopback origin, falling back to team.FORGE_ORIGIN."""
    try:
        published = docker("port", container("forgejo", "forgejo"), "3000/tcp")
    except (OSError, RuntimeError):
        return team.FORGE_ORIGIN
    first = published.strip().splitlines()[0] if published.strip() else ""
    return f"http://{first}" if first else team.FORGE_ORIGIN


def forgejo_operator(directory: Path, origin: str | None = None) -> Api:
    api = Api(origin or forge_origin())
    token = (directory / "secrets/operator").read_text().strip()
    api.headers["Authorization"] = "token " + token
    return api


def worker_docker_host() -> str | None:
    return os.environ.get("CAMPO_WORKER_DOCKER_HOST") or os.environ.get("DOCKER_HOST")


def collect(
    directory: Path, *, autonomous_merge: bool = False, tool_names: Sequence[str] = ()
) -> list[Result]:
    """Read the sandbox's saved team and probe it. Nothing is written."""
    results: list[Result] = []
    session = sync_review.owner(directory)
    if session is None:
        raise RuntimeError("This sandbox has no Paperclip team yet.")
    paperclip, managed = session
    project = paperclip.object(f"/api/projects/{managed['projectId']}")
    agents: list[dict[str, Any]] = paperclip.call(
        f"/api/companies/{managed['companyId']}/agents"
    )
    repository = team.admitted_repository(directory)
    rules = None
    if repository is None:
        results.append(
            Result("forgejo", "repository access", True, "no repository admitted yet")
        )
    else:
        full = f"{team.ORGANIZATION}/{repository}"
        results.append(
            doctor_result(
                directory.parent, project.get("leadAgentId"), int(time.time())
            )
        )
        origin = forge_origin()
        try:
            rules = organization.merge_rules(
                forgejo_operator(directory, origin),
                f"/api/v1/repos/{full}/branch_protections/main",
            )
        except ApiError as error:
            results.append(
                Result(
                    "forgejo",
                    "main merge allowlist",
                    False,
                    str(error),
                    "Protect main in the repository settings.",
                )
            )
    results += run_timeout_results(agents)
    results += model_results(directory, agents)
    results += tool_results(directory, agents, tool_names)
    results += review_gate_results(
        project, agents, rules, autonomous_merge=autonomous_merge
    )
    results += doctor_compute.results(directory)
    results += check_image_results(
        ROOT, docker_host=os.environ.get("CAMPO_RUNNER_DOCKER_HOST")
    )
    results += docker_host_results(
        os.environ.get("CAMPO_RUNNER_DOCKER_HOST"),
        worker_docker_host(),
    )
    return results


def main() -> None:
    from control_plane.sandbox.cache import show_image_receipt
    from control_plane.sandbox.install import PRIVATE

    request = json.loads(sys.stdin.read() or "{}")
    try:
        results = collect(
            PRIVATE / "team",
            autonomous_merge=merger.enabled(request.get("delivery")),
            **(
                {"tool_names": request["tool_names"]} if "tool_names" in request else {}
            ),
        )
        results += network_results(PRIVATE)
        results += disk_results()
        results += doctor_resources.results(PRIVATE, request.get("host_resources"))
        results += doctor_compute.results(PRIVATE)
        results += doctor_experiments.results(PRIVATE)
        results += delivery_results(PRIVATE, request.get("delivery"))
        results += file_checks.file_results(request.get("files") or {})
        results += worker_files.results(request.get("files") or {}, PRIVATE)
        if (PRIVATE / SPLIT_MARKER).is_file():
            results += doctor_mounts.results(PRIVATE)
    except (OSError, ValueError, KeyError, RuntimeError, ApiError) as error:
        sys.exit(f"Campo: doctor could not read the sandbox: {error}")
    show_image_receipt(PRIVATE)
    print(render(results), flush=True)
    sys.exit(1 if any(not item.ok for item in results) else 0)


if __name__ == "__main__":
    main()
