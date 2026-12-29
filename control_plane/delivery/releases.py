"""Check one deployment target from a trusted site timer, not a build callback."""

import fcntl
import json
import math
import sqlite3
import time
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class Candidate:
    artifact: str
    changes: list[str]
    users: list[str]
    author: str
    shared: bool
    irreversible: bool
    uncertain: bool


@dataclass(frozen=True)
class Plan:
    candidate: Candidate
    previous: str
    owner: str
    # Each named signal maps to [baseline, maximum absolute change].
    service: dict[str, list[float]]
    business: dict[str, list[float]]
    minimum_samples: int
    window_seconds: int

    def validate(self) -> None:
        c = self.candidate
        fields = [c.artifact, self.previous, self.owner, c.author, *c.changes, *c.users]
        if (
            not c.changes
            or not c.users
            or not all(item.strip() and item == item.strip() for item in fields)
        ):
            raise ValueError(
                "Name the combined changes, users, artifacts and owners without padding whitespace"
            )
        if c.artifact == self.previous or not self.service or not self.business:
            raise ValueError("Need a distinct recovery artifact and both signal groups")
        if self.service.keys() & self.business.keys():
            raise ValueError("Use distinct signal names")
        for count in (self.minimum_samples, self.window_seconds):
            if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
                raise ValueError("Use positive sample and window sizes")
        for name, (base, limit) in (self.service | self.business).items():
            if (
                not name.strip()
                or name != name.strip()
                or not all(map(math.isfinite, (base, limit)))
                or limit < 0
            ):
                raise ValueError("Invalid baseline or tolerance")


@dataclass(frozen=True)
class Authority:
    scope: Candidate
    permitted: bool = False
    held: bool = True
    human: str = ""
    impact_checker: str = ""
    protected_users: tuple[str, ...] = ()
    check_shared: bool = True


def boundary(candidate: Candidate, authority: Authority) -> str:
    """The site authenticates decisions. A hold always wins."""
    if (
        authority.scope != candidate
        or authority.held is not False
        or authority.permitted is not True
    ):
        return "Site hold or missing permission for this candidate"
    protected = {u.strip() for u in authority.protected_users if u.strip()}
    sensitive = {u.strip() for u in candidate.users}.intersection(protected)
    if (
        candidate.irreversible is not False
        or candidate.uncertain is not False
        or sensitive
    ):
        if not authority.human.strip():
            return "Needs a human decision"
    if candidate.shared is not False and authority.check_shared is not False:
        if authority.impact_checker.strip() in ("", candidate.author.strip()):
            return "Needs an independent impact check"
    return ""


@dataclass(frozen=True)
class Reading:
    operation: str
    since: int
    samples: int
    values: dict[str, float]


def assess(plan: Plan, reading: Reading) -> tuple[str, str]:
    if not isinstance(reading.samples, int) or reading.samples < plan.minimum_samples:
        return "wait", "Insufficient traffic"
    missing = []
    for name, (base, limit) in (plan.service | plan.business).items():
        value = reading.values.get(name)
        if value is None or not math.isfinite(value):
            missing.append(name)
        elif abs(value - base) > limit:
            return "fail", f"{name}: {value} outside {base} +/- {limit}"
    if missing:
        return "wait", "Missing signals: " + ", ".join(missing)
    return "pass", ""


class Site(Protocol):
    """Adapter to the existing release tool. Never load it from candidate code.

    Operation keys passed to ``request``, ``receipt``, and ``observe`` (and
    echoed in ``Reading.operation``) are:

    - ``deploy:<artifact>`` for initial rollout of ``plan.candidate.artifact``.
    - ``rollback:<artifact>`` for rolling back ``plan.candidate.artifact`` to
      ``plan.previous``.

    Notification keys passed to ``notify`` are:

    - ``rollback:<artifact>`` when a verification failure triggers rollback.
    - ``deploy:<artifact>:failed`` when a deploy receipt reports ``failed``.
    - ``rollback:<artifact>:failed`` when rollback fails receipt or verification.
    """

    def authority(self, plan: Plan) -> Authority: ...
    def recovery_allowed(self, plan: Plan) -> bool: ...
    def request(self, operation: str, plan: Plan) -> None: ...
    def receipt(self, operation: str, plan: Plan) -> str: ...
    def observe(self, operation: str, since: int, plan: Plan) -> Reading: ...
    def notify(self, key: str, owner: str, reason: str) -> None: ...


@dataclass
class Status:
    phase: str
    due: int = 0
    since: int = 0
    reason: str = ""
    failure: str = ""
    notified: bool = False


class Monitor:
    """One permanent database per target. Serialize timer runs across processes."""

    def __init__(self, path: Path, site: Site):
        self.path = path
        self.site = site

    def tick(self, plan: Plan | None = None) -> Status | None:
        """With a plan, enqueue or read only. Only the trusted timer advances work."""
        with (
            self.path.with_name(self.path.name + ".lock").open("a") as lock,
            closing(sqlite3.connect(self.path)) as db,
        ):
            fcntl.flock(lock, fcntl.LOCK_EX)
            db.execute(
                "CREATE TABLE IF NOT EXISTS releases (artifact TEXT PRIMARY KEY, plan TEXT, status TEXT, active INTEGER)"
            )
            if plan is not None:
                return self._register(db, plan)
            row = db.execute(
                "SELECT plan, status FROM releases WHERE active=1"
            ).fetchone()
            if not row:
                return None
            data = json.loads(row[0])
            data["candidate"] = Candidate(**data["candidate"])
            current = Plan(**data)
            status = Status(**json.loads(row[1]))
            if status.due <= int(time.time()):
                self._advance(db, current, status)
                self._save(db, current, status)
            return status

    @staticmethod
    def _register(db: sqlite3.Connection, plan: Plan) -> Status:
        plan.validate()
        artifact = plan.candidate.artifact
        encoded = json.dumps(asdict(plan), sort_keys=True)
        prior = db.execute(
            "SELECT plan, status FROM releases WHERE artifact=?", (artifact,)
        ).fetchone()
        if prior:
            if prior[0] != encoded:
                raise ValueError("Cannot replace a recorded release plan")
            return Status(**json.loads(prior[1]))
        if db.execute("SELECT 1 FROM releases WHERE active=1").fetchone():
            raise ValueError("Resolve the current release before expanding")
        db.execute(
            "INSERT INTO releases VALUES (?, ?, ?, 1)",
            (artifact, encoded, json.dumps(asdict(Status("deploy")))),
        )
        db.commit()
        return Status("deploy")

    def resolve(self, artifact: str, reason: str = "") -> Status:
        """Clear ``active`` on a stopped release while keeping its row for replay protection."""
        if not artifact.strip() or artifact != artifact.strip():
            raise ValueError("Name the stopped artifact without padding whitespace")
        with (
            self.path.with_name(self.path.name + ".lock").open("a") as lock,
            closing(sqlite3.connect(self.path)) as db,
        ):
            fcntl.flock(lock, fcntl.LOCK_EX)
            db.execute(
                "CREATE TABLE IF NOT EXISTS releases (artifact TEXT PRIMARY KEY, plan TEXT, status TEXT, active INTEGER)"
            )
            row = db.execute(
                "SELECT status, active FROM releases WHERE artifact=?", (artifact,)
            ).fetchone()
            if not row:
                raise ValueError(f"Unknown release artifact: {artifact}")
            status = Status(**json.loads(row[0]))
            if status.phase == "resolved" and row[1] == 0:
                return status
            if status.phase != "stopped" or row[1] != 1:
                raise ValueError(
                    f"Only a stopped active release can be resolved (got {status.phase})"
                )
            status.phase = "resolved"
            if reason.strip():
                status.reason = reason.strip()
            db.execute(
                "UPDATE releases SET status=?, active=0 WHERE artifact=?",
                (json.dumps(asdict(status)), artifact),
            )
            db.commit()
            return status

    @staticmethod
    def _save(db: sqlite3.Connection, plan: Plan, status: Status) -> None:
        active = status.phase not in ("accepted", "recovered", "resolved")
        db.execute(
            "UPDATE releases SET status=?, active=? WHERE artifact=?",
            (json.dumps(asdict(status)), active, plan.candidate.artifact),
        )
        db.commit()

    def _try_notify_rollback(self, plan: Plan, status: Status) -> None:
        if not status.failure or status.notified:
            return
        try:
            self.site.notify(
                "rollback:" + plan.candidate.artifact, plan.owner, status.failure
            )
        except Exception:  # pylint: disable=broad-exception-caught
            # An alerting outage must not delay an approved rollback; retry on later ticks.
            return
        status.notified = True

    def _advance(self, db: sqlite3.Connection, plan: Plan, status: Status) -> None:
        rollback = bool(status.failure)
        action = "rollback" if rollback else "deploy"
        key = action + ":" + plan.candidate.artifact
        if status.phase != "stopped":
            self._try_notify_rollback(plan, status)
        if status.phase == "escalate":
            self.site.notify(key + ":failed", plan.owner, status.reason)
            status.phase = "stopped"
        elif status.phase == action:
            if rollback:
                status.reason = (
                    "Recovery held"
                    if self.site.recovery_allowed(plan) is not True
                    else ""
                )
            else:
                status.reason = boundary(plan.candidate, self.site.authority(plan))
            if not status.reason:
                # Commit before the call: even a process death must lead to lookup.
                status.phase = "reconcile"
                self._save(db, plan, status)
                self.site.request(key, plan)
        elif status.phase == "reconcile":
            self._reconcile(key, action, plan, status)
        elif status.phase == "verify":
            self._verify(key, plan, status)

    def _reconcile(self, key: str, action: str, plan: Plan, status: Status) -> None:
        receipt = self.site.receipt(key, plan)
        if receipt == "applied":
            status.phase = "verify"
            status.since = int(time.time())
            status.due = status.since + plan.window_seconds
            status.reason = ""
        elif receipt == "absent":
            status.phase = action
        elif receipt == "failed":
            status.phase = "escalate"
            status.reason = action + " failed; inspect the target before continuing"
        else:
            status.reason = "Waiting for a definitive receipt"

    def _verify(self, key: str, plan: Plan, status: Status) -> None:
        reading = self.site.observe(key, status.since, plan)
        if (reading.operation, reading.since) != (key, status.since):
            return
        result, status.reason = assess(plan, reading)
        if result == "wait":
            # Back off a full window so sparse traffic or transient missing signals can
            # gather fresh samples without hammering the metrics backend every tick.
            # Trade-off: delays failure detection or acceptance by up to one extra window;
            # before shortening, test metrics rate limits and confirm partial windows cannot pass.
            status.due = int(time.time()) + plan.window_seconds
        elif result == "pass":
            status.phase = "recovered" if status.failure else "accepted"
        elif status.failure:
            status.phase = "escalate"
        else:
            status.failure = status.reason
            status.phase = "rollback"
