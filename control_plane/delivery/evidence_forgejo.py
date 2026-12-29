"""Find whether a reviewer can read a Forgejo repository, using the lead's token.

Part of the evidence check in `control_plane.delivery.evidence`. It only reads.
"""

from typing import Any, Protocol
from urllib.parse import quote

from control_plane.clients.http import ClientError, Response

# Whether the reviewer can open a reference.
YES = "yes"
NO = "no"
UNKNOWN = "unknown"

# Forgejo access levels that let an account read a repository's code.
_READ_LEVELS = frozenset({"read", "write", "admin", "owner"})

# A sentinel for "the service answered with an error we can't read as yes or no".
ERROR: Any = object()


class Forgejo(Protocol):
    """The one Forgejo call the check needs: a request that returns any status."""

    def request(self, method: str, path: str, body: Any = None) -> Response: ...


class ForgejoAccess:
    """Reads Forgejo objects and the reviewer's repository access, once per repo."""

    def __init__(self, client: Forgejo, login: str) -> None:
        self.client = client
        self.login = login
        self._cache: dict[tuple[str, str], tuple[str, str]] = {}

    def get(self, path: str) -> Any:
        """GET a Forgejo path: the body, None on 404, `ERROR` on anything else."""
        try:
            response = self.client.request("GET", path)
        except ClientError:
            return ERROR
        if response.status == 404:
            return None
        if not 200 <= response.status < 300:
            return ERROR
        return response.data if isinstance(response.data, (dict, list)) else {}

    def _status(self, path: str) -> int:
        try:
            return self.client.request("GET", path).status
        except ClientError:
            return 0

    def access(self, repo: str, unit: str = "repo.code") -> tuple[str, str]:
        key = (repo, unit)
        if key not in self._cache:
            self._cache[key] = self._lookup_access(repo, unit=unit)
        return self._cache[key]

    def _lookup_access(self, repo: str, unit: str = "repo.code") -> tuple[str, str]:
        """Find the reviewer's read access for `unit` with Forgejo's own model.

        Forgejo shows another account's permission only to a site admin or a
        repository admin. A plain collaborator gets 403 from both the permission
        and the team-member endpoints. Without that view the answer is `unknown`,
        never `yes`.
        """
        login = quote(self.login, safe="")
        meta = self.get(f"/repos/{repo}")
        if (
            isinstance(meta, dict)
            and unit == "repo.pulls"
            and meta.get("has_pull_requests") is False
        ):
            return NO, f"{repo} has pull requests disabled"
        # A repository is open to every account only when it is neither private
        # nor `internal` (Forgejo's flag for a public repository whose owner is
        # not public). Anything else goes through the permission lookup.
        if (
            isinstance(meta, dict)
            and meta.get("private") is False
            and meta.get("internal") is not True
        ):
            return YES, ""
        hidden = "the lead's Forgejo token can't see the reviewer's grants"
        permission = self.get(f"/repos/{repo}/collaborators/{login}/permission")
        if permission is None:
            return NO, f"Forgejo account {self.login} doesn't exist"
        if isinstance(permission, dict) and permission.get("permission"):
            return self._admin_access(
                repo, login, unit, str(permission["permission"]), hidden
            )
        if self._team_access(repo, login, unit=unit) == YES:
            return YES, ""
        if self._status(f"/repos/{repo}/collaborators/{login}") == 204:
            return YES, ""
        # Real Forgejo returns 404 (not 403) from /teams/{id}/members/{login} to
        # plain collaborators even when the user is a member, so 404 after a 403
        # permission lookup cannot prove non-membership.
        return UNKNOWN, hidden

    def _admin_access(
        self, repo: str, login: str, unit: str, level: str, hidden: str
    ) -> tuple[str, str]:
        if level not in _READ_LEVELS:
            return NO, f"{self.login} has Forgejo access `{level}` to {repo}"
        if level in ("admin", "owner"):
            return YES, ""
        # Forgejo's /permission endpoint returns repo-level read/write even
        # when a team's units_map omits `unit`. Direct collaborators get 204
        # here and have access across enabled units; team-only members get
        # 404 and must be checked against team units_map.
        collab = self._status(f"/repos/{repo}/collaborators/{login}")
        if collab == 204:
            return YES, ""
        if collab == 404:
            team = self._team_access(repo, login, unit=unit)
            if team == YES:
                return YES, ""
            if team == NO:
                return NO, f"{self.login} has no read access for `{unit}` on {repo}"
        return UNKNOWN, hidden

    def _team_access(self, repo: str, login: str, unit: str = "repo.code") -> str:
        """YES when a team that can read `unit` has the reviewer as a member.

        NO when every such team answers "not a member", UNKNOWN when any is hidden.
        """
        teams = self.get(f"/repos/{repo}/teams")
        if not isinstance(teams, list):
            return UNKNOWN
        hidden = False
        for team in teams:
            units = team.get("units_map")
            if isinstance(units, dict) and units:
                # Never fall back to team permission when units_map is present;
                # an omitted unit means the team does not grant that unit.
                level = str(units.get(unit) or "")
            else:
                level = str(team.get("permission") or "")
            if level not in _READ_LEVELS:
                continue
            status = self._status(f"/teams/{team['id']}/members/{login}")
            if status in (200, 204):
                return YES
            hidden = hidden or status != 404
        return UNKNOWN if hidden else NO
