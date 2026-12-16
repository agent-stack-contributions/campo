"""Trusted policy and grant resolution for managed Forgejo accounts."""

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

# Cap admitted repositories per team at 20 to stay well within Forgejo's
# single-page team/token listing limit (default page size 50, with two managed
# teams per repository = 40 teams) and keep per-enrollment token probes bounded.
# Exceeding 25 repositories would split team listings across pages and could
# miss managed teams during membership reconciliation.
MAX_REPOSITORIES = 20
ROLES = ("developer", "reviewer")
NAME = re.compile(r"[a-z0-9][a-z0-9_.-]*")


class Refusal(RuntimeError):
    """An enrollment could not safely converge."""


def is_v2(policy: dict[str, Any]) -> bool:
    version = policy.get("version", 1)
    if type(version) is not int or version not in (1, 2):
        raise Refusal("Unsupported Forgejo access policy version")
    return version == 2


def uuid(value: str) -> str:
    if str(UUID(value)) != value:
        raise Refusal("Expected a canonical Paperclip UUID")
    return value


@dataclass(frozen=True)
class Enrollment:  # pylint: disable=too-many-instance-attributes
    company: str
    project: str
    agent: str
    role: str
    owner: str
    repo: str
    team: int
    version: int = 1
    grants: dict[str, str] = field(default_factory=dict)
    teams: dict[str, dict[str, int]] = field(default_factory=dict)
    negative: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # JSON restores tuples as lists in saved lifecycle grants.
        object.__setattr__(self, "negative", tuple(self.negative))

    @classmethod
    def for_agent(
        cls,
        policy: dict[str, Any],
        company: str,
        project: str,
        agent: str,
        metadata: dict[str, Any] | None = None,
    ) -> "Enrollment":
        company, project, agent = map(uuid, (company, project, agent))
        rows = policy["companies"][company]
        if len(rows) > MAX_REPOSITORIES:
            raise Refusal("Too many repositories in the Forgejo access policy")
        teams = {target(row): row["teams"] for row in rows.values()}
        ids = [team for roles in teams.values() for team in roles.values()]
        if (
            len(teams) != len(rows)
            or len(set(ids)) != len(ids)
            or any(
                not roles
                or any(
                    role not in ROLES or type(team) is not int or team <= 0
                    for role, team in roles.items()
                )
                for roles in teams.values()
            )
        ):
            raise Refusal("Invalid approved team mapping")
        rules = policy["rules"][company]
        if rules is not None and set(rules) != set(teams):
            raise Refusal("Every admitted repository needs an explicit rule")
        if rules is None and len(teams) > 1:
            raise Refusal("Multiple repositories require an explicit access policy")
        grants = (
            agent_grants(rules, teams, metadata)
            if metadata is not None
            else policy["agents"][company].get(agent, {})
        )
        if any(
            repo not in teams or role not in teams[repo]
            for repo, role in grants.items()
        ):
            raise Refusal("Invalid approved agent grant")
        probe = policy["negativeRepository"]
        if probe in teams or not valid_target(probe):
            raise Refusal("Invalid negative repository probe")
        owner, repo = target(rows[project]).split("/")
        return cls(
            company,
            project,
            agent,
            "",
            owner,
            repo,
            0,
            2,
            grants,
            teams,
            (*sorted(set(teams) - set(grants)), probe),
        )

    @classmethod
    def approved(
        cls,
        policy: dict[str, Any],
        company: str,
        project: str,
        agent: str,
        role: str,
    ) -> "Enrollment":
        company, project, agent = map(uuid, (company, project, agent))
        row = policy["companies"][company][project]
        owner, repo = row["owner"], row["repo"]
        team = row["teams"][role]
        if (
            role not in ROLES
            or type(team) is not int
            or team <= 0
            or not all(re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", x) for x in (owner, repo))
            or len(set(row["teams"].values())) != len(row["teams"])
        ):
            raise Refusal("Invalid approved repository or role mapping")
        return cls(company, project, agent, role, owner, repo, team)

    @property
    def login(self) -> str:
        return "pc-" + UUID(self.agent).hex

    @property
    def profile(self) -> str:
        return "paperclip-" + self.agent

    @property
    def marker(self) -> str:
        return f"Managed by Paperclip company {self.company} for agent {self.agent}"

    @property
    def repository(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def token_name(self) -> str:
        if self.version == 2:
            identity = hashlib.sha256(
                f"{self.company}/{self.agent}".encode()
            ).hexdigest()[:16]
            grants = json.dumps(self.grants, sort_keys=True, separators=(",", ":"))
            digest = hashlib.sha256(grants.encode()).hexdigest()[:16]
            return f"campo-v2-{identity}-{digest}"
        identity = (
            f"{self.company}/{self.project}/{self.role}/{self.repository}/{self.team}"
        )
        return "campo-" + hashlib.sha256(identity.encode()).hexdigest()[:24]


def repository_role(approved: dict[str, Any], paperclip_role: str) -> str:
    role = approved["roles"].get(paperclip_role, approved.get("defaultRole"))
    if not isinstance(role, str):
        raise Refusal("The hire's Paperclip role has no approved Forgejo team.")
    return role


def valid_target(repository: str) -> bool:
    parts = repository.split("/")
    return len(parts) == 2 and all(NAME.fullmatch(part) for part in parts)


def target(row: dict[str, Any]) -> str:
    repository = f"{row['owner']}/{row['repo']}"
    if not valid_target(repository):
        raise Refusal("Invalid approved repository name")
    return repository


def agent_grants(
    rules: dict[str, Any] | None, repositories: Any, metadata: dict[str, Any]
) -> dict[str, str]:
    if rules is None:
        return dict.fromkeys(repositories, "developer")
    grants = {}
    for repository, rule in rules.items():
        for role in ROLES:
            if metadata.get("campoIdentity") in rule.get("identities", {}).get(
                role, []
            ) or metadata.get("campoRole") in rule.get(role, []):
                grants[repository] = role
                break  # When both match, the explicit developer grant includes review.
    return grants
