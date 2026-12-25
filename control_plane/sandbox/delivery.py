"""Run the pull-request delivery timer inside a guest on its own identity.

The delivery sync runs as a oneshot service: it reads the Git host, writes
Paperclip, and exits. A timer rather than an agent heartbeat is what keeps the
delivery loop closed while no agent happens to be awake, and it gives the loop a
clock that no approval waits on.

Two things this module refuses to borrow:

* the run key. A run key belongs to whatever run started it and dies with it, so
  the service carries a `process` agent of its own -- "Campo Delivery Service" --
  that never wakes on assignment. It is the actor a reviewer sees on review
  tasks, and the only identity the API accepts from a timer.
* write access to the Git host. The delivery timer reads pull requests, reviews,
  statuses, and checks and never writes one, so the credential it reads from the
  operator's file is the read-only one.

Both secrets live in a single mode-600 environment file, because a unit's
`ExecStart` is world-readable while its `EnvironmentFile` need not be.
"""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from control_plane.common import yaml_io
from control_plane.routing import config as routing_config
from control_plane.sandbox import actions, board, guest_network, install, services, team
from control_plane.sandbox.delivery_config import (
    OWNER_GATED_FILE,
    SLA_HOURS,
    _argument,
)
from control_plane.sandbox.delivery_config import (
    parse as parse,
)
from control_plane.sandbox.delivery_merge import (
    MERGE_ENVIRONMENT as MERGE_ENVIRONMENT,
)
from control_plane.sandbox.delivery_merge import (
    MERGE_SERVICE as MERGE_SERVICE,
)
from control_plane.sandbox.delivery_merge import (
    MERGE_TIMER as MERGE_TIMER,
)
from control_plane.sandbox.delivery_merge import (
    MERGE_UNIT as MERGE_UNIT,
)
from control_plane.sandbox.delivery_merge import (
    apply_merge as apply_merge,
)
from control_plane.sandbox.delivery_merge import (
    merge_disable as merge_disable,
)
from control_plane.sandbox.delivery_merge import (
    merge_enable as merge_enable,
)
from control_plane.sandbox.delivery_merge import (
    merge_units as merge_units,
)
from control_plane.systemd import ServiceSpec, TimerSpec, render_service, render_timer

# The unit pair the timer drives, and the file the service reads its secrets from.
UNIT = "campo-delivery-reconcile"
SERVICE = f"{UNIT}.service"
TIMER = f"{UNIT}.timer"
ENVIRONMENT = "delivery.env"
DIRECTORY = "delivery"
IDENTITY = "Campo Delivery Service"


@dataclass(frozen=True)
class Place:
    """Where one delivery loop runs: the Git host, the repository and the project."""

    git_url: str
    repository: str
    company: str
    project: str


@dataclass(frozen=True)
class Options:  # pylint: disable=too-many-instance-attributes
    """Everything one `ExecStart` line needs, with the secrets kept out of it."""

    place: Place
    reviewer_pool: str
    lead: str = ""
    sla_hours: float = SLA_HOURS
    environment: Path = Path("/dev/null")
    main_check_timeout: float = 30.0
    owner_gated: str = ""
    autonomous_merge: bool = False
    sandbox: str = ""

    def merge_command(self) -> str:
        """The merge service's command line: it needs the lead, to tell of a red main."""
        forwarded = [
            ("--git-url", self.place.git_url),
            ("--repository", self.place.repository),
            ("--company-id", self.place.company),
            ("--project-id", self.place.project),
            ("--lead", self.lead),
            ("--main-check-timeout", f"{self.main_check_timeout:g}"),
        ]
        if self.owner_gated:
            forwarded.append(("--owner-gated", self.owner_gated))
        arguments = " ".join(
            f"{name} {_argument(value, name)}" for name, value in forwarded
        )
        return f"/usr/bin/python3 -m control_plane.delivery.merge {arguments}"

    def command(self) -> str:
        """The reconciler's own command line, as the unit starts it."""
        forwarded = [
            ("--git-url", self.place.git_url),
            ("--repository", self.place.repository),
            ("--company-id", self.place.company),
            ("--project-id", self.place.project),
            ("--reviewer-pool", self.reviewer_pool),
            ("--landing", "merge" if self.autonomous_merge else "export"),
        ]
        if self.lead:
            forwarded.append(("--lead", self.lead))
        forwarded.append(("--sla-hours", f"{self.sla_hours:g}"))
        if self.sandbox:
            forwarded.append(("--sandbox", self.sandbox))
        if self.owner_gated:
            forwarded.append(("--owner-gated", self.owner_gated))
        staged = self.environment.parent / routing_config.STAGED
        if staged.is_file():
            # Staged by `routing.config.stage` only while routing is enabled.
            forwarded.append(("--routing", str(staged)))
        arguments = " ".join(
            f"{name} {_argument(value, name)}" for name, value in forwarded
        )
        return f"/usr/bin/python3 -m control_plane.delivery.reconcile {arguments}"


def units(options: Options) -> dict[str, str]:
    """The oneshot service and the timer that starts it, as systemd reads them.

    `Type=oneshot` is what keeps two runs from overlapping: the timer skips an
    activation while the previous one is still going. `OnActiveSec` gives the cycle
    its first tick, which `OnUnitActiveSec` alone cannot.
    """
    service = render_service(
        ServiceSpec(
            description="Reconcile Campo pull requests through Paperclip",
            after=("network-online.target",),
            working_directory=install.ROOT,
            environment_files=(str(options.environment),),
            exec_start=options.command(),
            state_directory=UNIT,
            state_directory_mode="0700",
            umask="0077",
            no_new_privileges="true",
        )
    )
    # Cadence rationale: 2 min balances fast review handoff (keeping idle time small
    # between push and reviewer wake) against Forgejo/Paperclip API load on a single
    # sandbox VM (30 polls/hour); lowering below ~30 s risks overlapping runs or
    # Paperclip rate limits, while raising past ~10 min stalls multi-PR sprints.
    # Re-check `tests/test_sandbox_delivery.py` and live Paperclip rate limits before
    # changing `OnUnitActiveSec` or `RandomizedDelaySec`.
    timer = render_timer(
        TimerSpec(
            description="Wake the Campo delivery reconciler",
            on_active_sec="2min",
            on_unit_active_sec="2min",
            randomized_delay_sec="20s",
            unit=SERVICE,
        )
    )
    return {SERVICE: service, TIMER: timer}


def _stage(directory: Path, name: str, content: str) -> bool:
    """Write one unit file unless the guest already holds exactly this one."""
    path = directory / name
    if path.is_file() and path.read_text() == content:
        return False
    install.run("sudo", "tee", str(path), data=content, capture=True)
    return True


def enable(directory: Path, options: Options) -> None:
    """Install the unit pair and start the timer, reloading only when it changed."""
    changed = False
    for name, content in units(options).items():
        changed = _stage(directory, name, content) or changed
    if changed:
        install.run("sudo", "systemctl", "daemon-reload")
    install.run("sudo", "systemctl", "enable", "--now", TIMER)


@contextmanager
def paused(mode: str, directory: Path = Path("/etc/systemd/system")) -> Iterator[None]:
    """Keep the delivery timers stopped while an apply changes the sandbox.

    An update restarts the VM, which starts these timers again. Two minutes later they
    would give agents new work, and the steps that need idle agents would refuse. On
    normal exit, restart any timer unit that still exists so unchanged timers do not
    stay stopped after a no-op apply. A failed `upgrade` or `vault` apply leaves them
    stopped: the restore also waits for idle agents, and the restart it makes brings
    the timers back.
    """
    present = [name for name in (TIMER, MERGE_TIMER) if (directory / name).is_file()]
    if present:
        install.run("sudo", "systemctl", "stop", *present)
    try:
        yield
    except BaseException:
        still_present = [name for name in present if (directory / name).is_file()]
        if still_present and mode not in ("upgrade", "vault"):
            install.run("sudo", "systemctl", "start", *still_present)
        raise
    else:
        still_present = [name for name in present if (directory / name).is_file()]
        if still_present:
            install.run("sudo", "systemctl", "start", *still_present)


def disable(directory: Path) -> None:
    """Stop and remove the timer, so a later `apply` cannot resurrect it.

    A fresh sandbox that never installed the timer has neither unit file;
    calling `systemctl disable --now` on a missing unit exits non-zero and
    would fail every apply with no `delivery:` block, so skip systemctl when
    both files are already absent.
    """
    if not (directory / TIMER).is_file() and not (directory / SERVICE).is_file():
        return
    install.run("sudo", "systemctl", "disable", "--now", TIMER)
    removed = False
    for name in (SERVICE, TIMER):
        if (directory / name).is_file():
            install.run("sudo", "rm", "-f", str(directory / name))
            removed = True
    if removed:
        install.run("sudo", "systemctl", "daemon-reload")


def identity(private: Path, api: Any, company: str) -> Any:
    """The delivery service's own Paperclip agent, created once and then reused."""
    return services.find_or_create(
        api,
        f"/api/companies/{company}/agents",
        IDENTITY,
        {
            "role": "general",
            "adapterType": "process",
            "runtimeConfig": {
                "heartbeat": {"enabled": False, "wakeOnAssignment": False}
            },
            "permissions": {"canAssignTasks": True},
            "metadata": {"campoDeliveryService": True},
        },
    )


def _require_actions(private: Path, conf: dict[str, Any], repository: str) -> None:
    """Refuse `autonomous_merge` unless Actions can run the check on the repository.

    Without Actions there is no `campo/check`, so nothing would ever merge and the
    pause issue would open instead. The refusal names both halves of the fix.
    """
    if not conf.get("autonomous_merge"):
        return
    if actions.opted_in(private, repository.split("/")[-1]):
        return
    raise ValueError(
        f"delivery.autonomous_merge needs Actions on the admitted repository "
        f"{repository}: list it in `actions.repositories`, and run on an "
        "x86-64 Linux host with KVM so the Runner VM can post the check."
    )


def _stage_owner_gated(private: Path, conf: dict[str, Any]) -> str:
    """Write the project's owner-gated globs where only root can read them.

    The list can be long and `_argument` refuses `*`, so the merge service reads it
    from a mode-600 file instead of a command line. An empty setting means "not
    configured": the merge service then applies Campo's own list.
    """
    if not conf.get("owner_gated"):
        return ""
    directory = private / DIRECTORY
    directory.mkdir(mode=0o700, exist_ok=True)
    staged = directory / OWNER_GATED_FILE
    yaml_io.atomic_write_text(
        staged, json.dumps(conf["owner_gated"], indent=2) + "\n", mode=0o600
    )
    return str(staged)


def credentials(
    private: Path,
    conf: dict[str, Any],
    api: Any,
    routing: Any = None,
    *,
    sandbox: str = "",
) -> Options | None:
    """Write the service's environment file and describe its command line.

    `None` means the sandbox is not ready for the timer: nothing is admitted, the
    project is unknown, or the operator has not staged the read-only Forgejo
    credential. Each of those is reported by the caller, never guessed at.
    """
    policy = private / "team" / team.POLICY
    if not policy.is_file():
        return None
    managed = json.loads(policy.read_text())
    repository = team.admitted_repository(private / "team")
    if not repository or not managed.get("companyId") or not managed.get("projectId"):
        return None
    _require_actions(private, conf, repository)
    token = Path(str(conf.get("token_file", "")))
    if not token.is_file() or not token.read_text().strip():
        return None
    if api is None:
        return None
    pool = str(conf.get("reviewer_pool", ""))
    if not pool or not isinstance(routing, dict) or not routing.get("enabled"):
        # Review-wake picks reviewers only from a routing pool; without one it
        # would have nobody to wake, so the timer is not installed.
        return None
    if pool not in routing.get("pools", {}):
        raise ValueError(f"delivery.reviewer_pool {pool} is not a routing pool")
    agent = identity(private, api, managed["companyId"])
    directory = private / DIRECTORY
    directory.mkdir(mode=0o700, exist_ok=True)
    gated = _stage_owner_gated(private, conf)
    # Paperclip's POST /api/agents/:id/keys only accepts scope.kind in
    # {"standard", "task_bridge", "skill_test"}; "standard" is the general
    # agent API key scope used by the delivery reconciler service.
    board.provision_delivery_key(directory, api, agent["id"], {"kind": "standard"})
    key = (directory / "paperclip.token").read_text().strip()
    environment = directory / ENVIRONMENT
    env_lines = [
        f"PAPERCLIP_API_URL={managed['paperclipApiUrl']}",
        f"PAPERCLIP_API_KEY={key}",
        f"CAMPO_GIT_TOKEN={token.read_text().strip()}",
    ]
    # Paperclip requires an active heartbeat run ID (`X-Paperclip-Run-Id`) for
    # agent API keys writing across issues; host systemd timers run outside a
    # heartbeat run, so stage the sandbox owner session credentials alongside
    # the delivery key in the same mode-600 environment file.
    owner_password = private / "paperclip-password"
    if owner_password.is_file() and owner_password.read_text().strip():
        env_lines.extend(
            [
                f"PAPERCLIP_OWNER_EMAIL={install.EMAIL}",
                f"PAPERCLIP_OWNER_PASSWORD={owner_password.read_text().strip()}",
            ]
        )
    env_lines.append("")
    yaml_io.atomic_write_text(environment, "\n".join(env_lines), mode=0o600)
    routing_config.stage(directory, routing)
    lead = str(conf.get("lead", "")) or str(
        api.object(f"/api/projects/{managed['projectId']}").get("leadAgentId") or ""
    )
    if not lead:
        raise ValueError("the project has no lead agent for a red main to reach")
    qualified = repository if "/" in repository else f"{team.ORGANIZATION}/{repository}"
    return Options(
        place=Place(
            git_url=str(conf.get("git_url") or team.GIT_ORIGIN),
            repository=qualified,
            company=managed["companyId"],
            project=managed["projectId"],
        ),
        reviewer_pool=pool,
        lead=lead,
        sla_hours=float(conf.get("sla_hours", SLA_HOURS)),
        environment=environment,
        # Default 30 min: long enough for a 5-15 min offline campo/check run plus runner
        # queue delay without false pauses, short enough to halt merges within half an
        # hour if the runner stops posting checks on main.
        main_check_timeout=float(conf.get("main_check_timeout", 30.0)),
        owner_gated=gated,
        autonomous_merge=bool(conf.get("autonomous_merge")),
        sandbox=sandbox,
    )


def owner(private: Path) -> Any | None:
    """The sandbox's own Paperclip owner client, or `None` before it is set up."""
    policy = private / "team" / team.POLICY
    if not policy.is_file():
        return None
    try:
        return team.paperclip_owner(private / "team", json.loads(policy.read_text()))
    except (OSError, KeyError, TypeError, ValueError):
        return None


def route_pools(private: Path, routing: Any) -> list[str]:
    """Create the pool and tier labels a `routing:` block declares, once.

    Idempotent: the sync reads the company's labels before it writes, so a
    second apply adds nothing. A sandbox with no routing block, or with routing
    disabled, creates nothing, and before the team exists there is no company to
    label, so a missing policy is a no-op.
    """
    if not isinstance(routing, dict) or not routing.get("enabled"):
        return []
    api = owner(private)
    policy = private / "team" / team.POLICY
    if api is None or not policy.is_file():
        return []
    return routing_config.apply(
        api, json.loads(policy.read_text())["companyId"], routing
    )


def apply(  # noqa: PLR0913 -- the apply request's own pieces
    conf: dict[str, Any] | None,
    private: Path,
    api: Any = None,
    directory: Path = Path("/etc/systemd/system"),
    forge: Callable[[], Any] | None = None,
    routing: Any = None,
    *,
    sandbox: str = "",
) -> str:
    """Reconcile the guest timer with the operator's `delivery:` block.

    Returns the action taken, because "waiting" is a real answer: a sandbox with
    no admitted repository, no project or no read-only token has nothing to
    reconcile yet, and silence would read like success. `enabled: false` stops
    and removes the timer rather than leaving the previous apply's copy behind.
    `forge` opens the owner's session on the sandbox Forgejo for `campo-merge`.
    """
    if not conf or not conf.get("enabled", True):
        disable(directory)
        if (private / DIRECTORY).is_dir():
            routing_config.stage(private / DIRECTORY, None)
        apply_merge(conf, private, None, directory, forge)
        return "disabled"
    options = credentials(
        private, conf, api or owner(private), routing, sandbox=sandbox
    )
    if options is None:
        disable(directory)
        if (private / DIRECTORY).is_dir():
            routing_config.stage(private / DIRECTORY, None)
        apply_merge(conf, private, None, directory, forge)
        return "waiting for a repository, a project and a read-only token"
    enable(directory, options)
    merge = apply_merge(conf, private, options, directory, forge)
    return "enabled" + (", autonomous merge on" if merge == "enabled" else "")


def apply_guest(request: dict[str, Any], private: Path, vars_: dict[str, Any]) -> None:
    """Reconcile delivery timers and routing labels from a guest apply request."""
    before = guest_network.local_model_probe_routes(private)
    outcome = apply_from_inventory(
        request.get("delivery"),
        private,
        vars_,
        routing=request.get("routing"),
        sandbox=request.get("sandbox_name", ""),
    )
    if guest_network.local_model_probe_routes(private) != before:
        install.rewrite_firewall(private)
    if request.get("delivery"):
        print(f"Delivery reconciler: {outcome}.")
    created = route_pools(private, request.get("routing"))
    if created:
        print(f"Routing labels: created {', '.join(created)}.", flush=True)


def apply_from_inventory(
    conf: dict[str, Any] | None,
    private: Path,
    vars_: dict[str, Any],
    *,
    routing: dict[str, Any] | None = None,
    sandbox: str = "",
) -> str:
    """Reconcile delivery timers using the sandbox's saved Forgejo endpoint."""
    from urllib.parse import urlsplit

    from control_plane.sandbox import forge as sandbox_forge

    endpoint = vars_["stack_components"]["forgejo"]["endpoint"]
    return apply(
        conf,
        private,
        forge=lambda: sandbox_forge.local_forge(urlsplit(endpoint).port or 0),
        routing=routing,
        sandbox=sandbox,
    )
