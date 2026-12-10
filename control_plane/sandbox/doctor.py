"""Check a sandbox's setup without changing configuration or data (`campo sandbox doctor`).

Doctor is the non-mutating check mode of apply. It reads the saved team policy and probes
the same expectations apply sets up: each role's Forgejo access, the Paperclip review gate
and the check environment. The Forgejo access rules live in
`control_plane.forgejo_access.check`; doctor calls them and never copies them.

Doctor signs in as the Paperclip owner (creating a server-side session) to read project
and agent state; every other probe is a read or a request the server refuses before it
changes repository, issue or configuration state. The mutating recovery drills (a
duplicate review after a timeout, apply while the primary model is down, recovery from a
rejected sync proposal) run in the disposable test suite (`tests/test_recovery_drills.py`),
not here.

Exit code 0: every check passed. Exit code 1: at least one failed; each failure names
the service, the role or object, the capability and the fix.
"""

import os
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from control_plane.forgejo_access import check
from control_plane.sandbox import organization, sync_review, team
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


@dataclass(frozen=True)
class Result:
    """One named expectation. `subject` is a role, an object or a service part."""

    service: str
    subject: str
    ok: bool
    detail: str = ""
    fix: str = ""
    # True when doctor can't tell. A skipped check is shown, never reported as a PASS,
    # and doesn't fail the run.
    skipped: bool = False

    def __str__(self) -> str:
        label = "SKIP" if self.skipped else "PASS" if self.ok else "FAIL"
        head = f"{label} {self.service} {self.subject}"
        text = f"{head}: {self.detail}" if self.detail else head
        return text if self.ok and not self.skipped else f"{text}\n  fix: {self.fix}"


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
) -> list[Result]:
    """Check what Paperclip needs for `in_review` (a lead and an independent
    reviewer) and that only the owner can merge on Forgejo."""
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
    expected = {
        "enable_merge_whitelist": True,
        "merge_whitelist_usernames": [owner],
        "merge_whitelist_teams": [],
    }
    if merge_rules == expected:
        results.append(Result("forgejo", "main merge allowlist", True, owner + " only"))
    else:
        results.append(
            Result(
                "forgejo",
                "main merge allowlist",
                False,
                f"expected only {owner} to merge, found {merge_rules}",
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
    root: Path, inspect: Callable[[str], None] | None = None
) -> list[Result]:
    """Check that the pinned check image exists locally; doctor doesn't build it."""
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
    try:
        (inspect or (lambda value: docker("image", "inspect", value)))(image)
    except (RuntimeError, OSError) as error:
        return [
            Result(
                "check-environment",
                "check image",
                False,
                f"{image} is not reachable ({error})",
                "Load or pull the pinned image on the sandbox's Docker host.",
            )
        ]
    return [Result("check-environment", "check image", True, image)]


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


def collect(directory: Path) -> list[Result]:
    """Read the sandbox's saved team and probe it. Nothing is written."""
    from control_plane.sandbox import lead_access  # needs the guest's Docker tooling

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
        lead = project.get("leadAgentId")
        login = "pc-" + UUID(lead).hex if lead else None
        try:
            token = lead_access.profile_token()
        except (OSError, ValueError, RuntimeError):
            # No token: the shared check reports the credential failure for the role,
            # and the review gate and the environment are still checked.
            token = None
        origin = forge_origin()
        roles = {"developer": (token, login)}
        results += access_results(origin, full, roles)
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
    results += review_gate_results(project, agents, rules)
    results += check_image_results(ROOT)
    results += docker_host_results(
        os.environ.get("CAMPO_RUNNER_DOCKER_HOST"),
        worker_docker_host(),
    )
    return results


def main() -> None:
    from control_plane.sandbox.install import PRIVATE

    sys.stdin.read()  # the host sends an empty request
    try:
        results = collect(PRIVATE / "team")
    except (OSError, ValueError, KeyError, RuntimeError, ApiError) as error:
        sys.exit(f"Campo: doctor could not read the sandbox: {error}")
    print(render(results), flush=True)
    sys.exit(1 if any(not item.ok for item in results) else 0)


if __name__ == "__main__":
    main()
