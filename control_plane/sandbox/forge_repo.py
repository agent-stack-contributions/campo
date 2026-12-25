"""Forgejo repository, branch-protection, and Actions policy helpers."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from control_plane.clients.forgejo import paginate
from control_plane.clients.http import JsonClient
from control_plane.sandbox import actions
from control_plane.sandbox.services import Api, ApiError

PROTECTION = {
    "enable_push": False,
    "enable_push_whitelist": False,
    "required_approvals": 1,
    "dismiss_stale_approvals": True,
    "ignore_stale_approvals": False,
    "block_on_rejected_reviews": True,
    "apply_to_admins": True,
}


@dataclass(frozen=True)
class Repository:
    """One Forgejo repository handle used to import, protect, and sync commits."""

    api: Api
    alias: str
    operation: str
    owner: str = "owner"
    # The team directory whose Paperclip lead reviews syncs. None without a team.
    review: Path | None = None
    # Opted in by the sandbox YAML's actions.repositories. Off unless named there.
    actions: bool = False

    @property
    def route(self) -> str:
        return f"/api/v1/repos/{self.owner}/{self.alias}"

    @property
    def marker(self) -> str:
        return f"Campo repository handoff {self.operation}"

    @property
    def origin(self) -> str:
        return f"{self.api.origin}/{self.owner}/{self.alias}.git"

    @property
    def headers(self) -> str:
        return "Authorization: " + self.api.headers["Authorization"]

    def pages(self, path: str) -> list[dict[str, Any]]:
        """Every item of a Forgejo list under this repository, over all pages."""
        cert = getattr(self.api, "cert", None)
        client = JsonClient(
            self.api.origin,
            auth_header=self.api.headers["Authorization"],
            headers={"Origin": self.api.origin},
            timeout=10,
            cafile=str(cert) if cert is not None else None,
            cookies=True,
        )
        return paginate(client, self.route + path)

    def require_owned(self) -> dict[str, Any]:
        saved = self.api.object(self.route)
        if (
            saved.get("description") != self.marker
            or saved.get("full_name") != f"{self.owner}/{self.alias}"
            or saved.get("default_branch") != "main"
            or saved.get("private") is not True
            or saved.get("mirror") is not False
            or saved.get("fork") is not False
        ):
            raise ValueError(
                f"Forgejo repository {self.alias} does not belong to this import."
            )
        return saved

    def prepare(self) -> None:
        try:
            saved = self.require_owned()
        except ApiError as error:
            if error.status != 404:
                raise
            route = (
                "/api/v1/user/repos"
                if self.owner == "owner"
                else f"/api/v1/orgs/{self.owner}/repos"
            )
            self.api.call(
                route,
                {
                    "name": self.alias,
                    "description": self.marker,
                    "default_branch": "main",
                    "private": True,
                    "auto_init": False,
                },
            )
            saved = self.require_owned()
        if saved.get("has_actions") is not self.actions:
            # Delete the registrations while Actions are still on: the runners
            # route can answer 404 once they are off, and a failed delete must
            # leave `has_actions` set so the next prepare retries it.
            if not self.actions:
                self.delete_runners()
            self.api.call(self.route, {"has_actions": self.actions}, method="PATCH")
        self.require_actions_policy()

    def require_actions_disabled(self) -> None:
        if self.require_owned().get("has_actions") is not False:
            raise RuntimeError(f"Forgejo Actions are still enabled for {self.alias}.")

    def require_actions_policy(self) -> None:
        """Actions match the opt-in in both directions; the default is off."""
        if not self.actions:
            self.require_actions_disabled()
            return
        if self.require_owned().get("has_actions") is not True:
            raise RuntimeError(
                f"Forgejo Actions are not enabled for opted-in {self.alias}."
            )
        for runner in self.runners():
            labels = {
                label if isinstance(label, str) else str(label.get("name", label))
                for label in runner["labels"]
            }
            if not labels or any(
                label.split(":", 1)[0] not in actions.LABELS for label in labels
            ):
                raise RuntimeError(
                    f"{self.alias} has a Runner without a Campo label: "
                    f"{runner.get('name')}."
                )

    def runners(self) -> list[dict[str, Any]]:
        rows: dict[str, Any] | list[dict[str, Any]] = self.api.call(
            self.route + "/actions/runners"
        )
        return rows if isinstance(rows, list) else rows.get("runners") or []

    def delete_runners(self) -> None:
        """Opting out removes the repository's runner registrations.

        Actions are still on when this runs, but the runners route can answer a
        404, so a missing route means there is nothing left to delete.
        """
        try:
            runners = self.runners()
        except ApiError as error:
            if error.status != 404:
                raise
            return
        for runner in runners:
            self.api.call(
                f"{self.route}/actions/runners/{runner['id']}", method="DELETE"
            )

    def latest_check(self, head: str) -> str | None:
        """The latest `campo/check` state on this exact commit, or None without one.

        The statuses are read from the head commit's own route, and a later status
        replaces an earlier one, so a success on another commit or one that a newer
        run overwrote can't satisfy the gate.
        """
        rows: list[dict[str, Any]] = self.pages(f"/commits/{head}/statuses")
        # Statuses are read from the head commit's own route, so `mine` already
        # belongs to `head`; a Forgejo status carries no own `sha` to re-check.
        mine = [row for row in rows if row.get("context") == actions.CHECK]
        latest = max(mine, key=lambda row: row.get("id", 0), default=None)
        return str(latest["status"]) if latest else None

    def check_state(self, head: str) -> str:
        """The latest `campo/check` state on this exact commit; missing is pending."""
        return self.latest_check(head) or "pending"

    def protect(self, *, create: bool = False) -> None:
        endpoint = self.route + "/branch_protections/main"
        try:
            saved = self.api.object(endpoint)
        except ApiError as error:
            if error.status != 404 or not create:
                raise
            self.api.call(
                self.route + "/branch_protections", {"rule_name": "main", **PROTECTION}
            )
            saved = self.api.object(endpoint)
        if saved.get("rule_name") != "main" or not (
            self.gated(saved) if self.actions else self.baseline(saved)
        ):
            raise RuntimeError(
                f"Forgejo main protection does not match for {self.alias}."
            )

    @staticmethod
    def baseline(saved: dict[str, Any]) -> bool:
        return all(saved.get(field) == value for field, value in PROTECTION.items())

    @staticmethod
    def gated(saved: dict[str, Any]) -> bool:
        """An opted-in repository takes its gate from the operator's delivery policy.

        Reads these fields back without modifying them and accepts the baseline,
        or a stricter gate: at least the baseline's approvals and, once status
        checks are required, `campo/check` and a protected `.forgejo/**`.
        """
        loose = {"required_approvals"}
        if not all(
            saved.get(field) == value
            for field, value in PROTECTION.items()
            if field not in loose
        ):
            return False
        if (saved.get("required_approvals") or 0) < PROTECTION["required_approvals"]:
            return False
        if not saved.get("enable_status_check"):
            return True
        patterns = (saved.get("protected_file_patterns") or "").split(";")
        return actions.CHECK in (
            saved.get("status_check_contexts") or []
        ) and actions.PROTECTED_PATTERN in [pattern.strip() for pattern in patterns]
