"""Run the review-wake reconciler from a guest timer, on its own identity.

The reconciler is a oneshot: it reads Forgejo, writes Paperclip and exits. A timer
rather than an agent heartbeat is what keeps the delivery loop closed while no
agent happens to be awake, and it gives the loop a clock that no approval waits on.

Two things this module refuses to borrow:

* the run key. A run key belongs to whatever run started it and dies with it, so
  the service carries a `process` agent of its own -- "Campo Delivery Service" --
  that never wakes on assignment. It is the actor a reviewer sees on the head
  tasks, and the only identity the API accepts from a timer.
* write access to Forgejo. P0.1a reads pull requests, reviews, statuses and
  checks and never writes one, so the credential it reads from the operator's
  file is the read-only one.

Both secrets live in a single mode-600 environment file, because a unit's
`ExecStart` is world-readable while its `EnvironmentFile` need not be.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from control_plane.routing import config as routing_config
from control_plane.sandbox import board, install, services, settings, team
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

# The unit pair the timer drives, and the file the service reads its secrets from.
UNIT = "campo-delivery-reconcile"
SERVICE = f"{UNIT}.service"
TIMER = f"{UNIT}.timer"
ENVIRONMENT = "delivery.env"
DIRECTORY = "delivery"
IDENTITY = "Campo Delivery Service"
# Fields of the operator's `delivery:` block, and the reconciler's own default.
FIELDS = {
    "reviewer_pool",
    "lead",
    "stall_after",
    "enabled",
    "token_file",
    "forgejo",
    "autonomous_merge",
    "main_check_timeout",
}
# Default stall threshold (24 h) and upper bound (720 h = 30 days) for `stall_after`:
# 24 h lets an overnight or 5-hour-quota-paused reviewer finish without false chases
# while still escalating a genuinely forgotten PR within a day; the 720 h cap catches
# typos (such as passing seconds instead of hours) that would silently disable stall
# detection. Re-test stall/escalation timing in `tests/test_review_wake.py` before
# changing either bound.
SLA_HOURS = 24.0
MAX_SLA_HOURS = 24 * 30
# The agent-ID reviewer and pool, replaced by `reviewer_pool` (M3.2-R5).
RETIRED = ("reviewer", "pool")
# `parse` skips the routing cross-check unless the settings loader passes routing.
UNCHECKED: Any = object()


def _agent(value: object, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", value
    ):
        raise ValueError(f"{label} must be a Paperclip agent ID")
    return value


def _argument(value: str, label: str) -> str:
    """A unit `ExecStart` argument: systemd splits on whitespace, so none may be in it."""
    if not value or not re.fullmatch(r"[A-Za-z0-9._:/@+=,-]{1,200}", value):
        raise ValueError(f"{label} must be a single unquoted argument")
    return value


def _who(conf: dict[str, Any], result: dict[str, Any]) -> None:
    """The agents a delivery block names, validated."""
    if "lead" in conf:
        result["lead"] = _agent(conf["lead"], "delivery.lead")
    if "reviewer_pool" in conf:
        result["reviewer_pool"] = routing_config.pool_name_of(
            conf["reviewer_pool"], "delivery.reviewer_pool"
        )


def _when(conf: dict[str, Any], result: dict[str, Any]) -> None:
    """The timing and on/off switches a delivery block names, validated."""
    if "stall_after" in conf:
        hours = conf["stall_after"]
        if type(hours) not in (int, float) or not 0 <= hours <= MAX_SLA_HOURS:
            raise ValueError("delivery.stall_after must be hours between 0 and 720")
        result["stall_after"] = float(hours)
    if "enabled" in conf and type(conf["enabled"]) is not bool:
        raise ValueError("delivery.enabled must be true or false")
    result["enabled"] = conf.get("enabled", True)
    # Off unless the operator says so: only the `reference` sandbox turns it on.
    if "autonomous_merge" in conf and type(conf["autonomous_merge"]) is not bool:
        raise ValueError("delivery.autonomous_merge must be true or false")
    if result["enabled"] or "autonomous_merge" in conf:
        result["autonomous_merge"] = conf.get("autonomous_merge", False)
    if "main_check_timeout" in conf:
        minutes = conf["main_check_timeout"]
        if type(minutes) not in (int, float) or not 1 <= minutes <= 24 * 60:
            raise ValueError(
                "delivery.main_check_timeout must be minutes between 1 and 1440"
            )
        result["main_check_timeout"] = float(minutes)


def parse(
    value: object, directory: Path | None = None, routing: Any = UNCHECKED
) -> dict[str, Any]:
    """The operator's `delivery:` block, or the defaults when it is absent.

    `reviewer_pool` names the routing pool whose available members review heads
    (`delivery.reviewer` and `delivery.pool` are retired); `lead` is the agent that
    names who hears of a red `main`. `token_file` is the read-only
    Forgejo credential the service reads at start, and `enabled` defaults to true:
    a sandbox with a Forgejo team wants the loop closed without being asked.
    """
    if value is None:
        return {}
    for retired in RETIRED:
        if isinstance(value, dict) and retired in value:
            raise ValueError(
                f"delivery.{retired} is retired: name a routing pool with "
                "delivery.reviewer_pool instead of agent IDs."
            )
    conf = settings.mapping(value, FIELDS, "delivery")
    result: dict[str, Any] = {}
    _who(conf, result)
    _when(conf, result)
    if result["enabled"] and "reviewer_pool" not in result:
        raise ValueError("delivery.reviewer_pool is required when delivery is enabled")
    if "token_file" in conf:
        result["token_file"] = settings.file_ref(
            conf["token_file"], directory or Path.cwd(), "delivery.token_file"
        )
    if "forgejo" in conf:
        result["forgejo"] = _argument(conf["forgejo"], "delivery.forgejo")
    if routing is not UNCHECKED and result["enabled"]:
        routing_config.require_pool(result.get("reviewer_pool"), routing)
    if result.get("autonomous_merge") and "lead" not in result:
        raise ValueError("delivery.autonomous_merge needs delivery.lead")
    return result


@dataclass(frozen=True)
class Place:
    """Where one delivery loop runs: the forge, the repository and the project."""

    forgejo: str
    repository: str
    company: str
    project: str


@dataclass(frozen=True)
class Options:
    """Everything one `ExecStart` line needs, with the secrets kept out of it."""

    place: Place
    reviewer_pool: str
    lead: str = ""
    sla_hours: float = SLA_HOURS
    environment: Path = Path("/dev/null")
    main_check_timeout: float = 30.0

    def merge_command(self) -> str:
        """The merge service's command line: it needs the lead, to tell of a red main."""
        forwarded = [
            ("--forgejo", self.place.forgejo),
            ("--repository", self.place.repository),
            ("--company", self.place.company),
            ("--project", self.place.project),
            ("--lead", self.lead),
            ("--main-check-timeout", f"{self.main_check_timeout:g}"),
        ]
        arguments = " ".join(
            f"{name} {_argument(value, name)}" for name, value in forwarded
        )
        return f"/usr/bin/python3 -m control_plane.review_wake.merge {arguments}"

    def command(self) -> str:
        """The reconciler's own command line, as the unit starts it."""
        forwarded = [
            ("--forgejo", self.place.forgejo),
            ("--repository", self.place.repository),
            ("--company", self.place.company),
            ("--project", self.place.project),
            ("--reviewer-pool", self.reviewer_pool),
        ]
        if self.lead:
            forwarded.append(("--lead", self.lead))
        forwarded.append(("--sla-hours", f"{self.sla_hours:g}"))
        staged = self.environment.parent / routing_config.STAGED
        if staged.is_file():
            # Staged by `routing.config.stage` only while routing is enabled.
            forwarded.append(("--routing", str(staged)))
        arguments = " ".join(
            f"{name} {_argument(value, name)}" for name, value in forwarded
        )
        return f"/usr/bin/python3 -m control_plane.review_wake.reconcile {arguments}"


def units(options: Options) -> dict[str, str]:
    """The oneshot service and the timer that starts it, as systemd reads them.

    `Type=oneshot` is what keeps two runs from overlapping: the timer skips an
    activation while the previous one is still going. `OnBootSec` gives the cycle
    its first tick, which `OnUnitActiveSec` alone cannot.
    """
    service = f"""[Unit]
Description=Reconcile Campo pull requests through Paperclip
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory={install.ROOT}
EnvironmentFile={options.environment}
ExecStart={options.command()}
UMask=0077
NoNewPrivileges=true
"""
    # Cadence rationale: 2 min balances fast review handoff (keeping idle time small
    # between push and reviewer wake) against Forgejo/Paperclip API load on a single
    # sandbox VM (30 polls/hour); lowering below ~30 s risks overlapping runs or
    # Paperclip rate limits, while raising past ~10 min stalls multi-PR sprints.
    # Re-check `tests/test_sandbox_delivery.py` and live Paperclip rate limits before
    # changing `OnUnitActiveSec` or `RandomizedDelaySec`.
    timer = f"""[Unit]
Description=Wake the Campo delivery reconciler

[Timer]
OnBootSec=2min
OnUnitActiveSec=2min
RandomizedDelaySec=20s
Persistent=true
Unit={SERVICE}

[Install]
WantedBy=timers.target
"""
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


def credentials(
    private: Path, conf: dict[str, Any], api: Any, routing: Any = None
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
    # Paperclip's POST /api/agents/:id/keys only accepts scope.kind in
    # {"standard", "task_bridge", "skill_test"}; "standard" is the general
    # agent API key scope used by the delivery reconciler service.
    board.provision_delivery_key(directory, api, agent["id"], {"kind": "standard"})
    key = (directory / "paperclip.token").read_text().strip()
    environment = directory / ENVIRONMENT
    environment.touch(mode=0o600)
    env_lines = [
        f"PAPERCLIP_API_URL={managed['paperclipApiUrl']}",
        f"PAPERCLIP_API_KEY={key}",
        f"CAMPO_FORGEJO_TOKEN={token.read_text().strip()}",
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
    environment.write_text("\n".join(env_lines))
    environment.chmod(0o600)
    routing_config.stage(directory, routing)
    qualified = repository if "/" in repository else f"{team.ORGANIZATION}/{repository}"
    return Options(
        place=Place(
            forgejo=str(conf.get("forgejo") or team.GIT_ORIGIN),
            repository=qualified,
            company=managed["companyId"],
            project=managed["projectId"],
        ),
        reviewer_pool=pool,
        lead=str(conf.get("lead", "")),
        sla_hours=float(conf.get("stall_after", SLA_HOURS)),
        environment=environment,
        # Default 30 min: long enough for a 5-15 min offline campo/check run plus runner
        # queue delay without false pauses, short enough to halt merges within half an
        # hour if the runner stops posting checks on main.
        main_check_timeout=float(conf.get("main_check_timeout", 30.0)),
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
        apply_merge(conf, private, None, directory, forge)
        return "disabled"
    options = credentials(private, conf, api or owner(private), routing)
    if options is None:
        disable(directory)
        apply_merge(conf, private, None, directory, forge)
        return "waiting for a repository, a project and a read-only token"
    enable(directory, options)
    merge = apply_merge(conf, private, options, directory, forge)
    return "enabled" + (", autonomous merge on" if merge == "enabled" else "")


def apply_guest(request: dict[str, Any], private: Path, vars_: dict[str, Any]) -> None:
    """Reconcile delivery timers and routing labels from a guest apply request."""
    outcome = apply_from_inventory(
        request.get("delivery"), private, vars_, routing=request.get("routing")
    )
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
    )
