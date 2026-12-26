"""Synthetic Forgejo/Hermes fixture for agent-access reconciler tests."""

import base64
from importlib import import_module

MODULE = vars(import_module("components.git-host.forgejo.agent-access.reconcile"))


class Fixture:
    """Synthetic endpoint state, grouped in one ``_state`` dict.

    The public names tests and the dispatch methods use are delegated to
    that dict via __getattr__/__setattr__, so the fixture keeps a single
    instance attribute instead of one per piece of state.
    """

    def __init__(self):
        # Live teams as they stood before repo.actions: read was granted.
        # Apply must repair these, and a second apply must not touch them.
        self.__dict__["_state"] = {
            "accounts": {},
            "profiles": {},
            "members": set(),
            "tokens": {},
            "last_token_id": 0,
            "teams": {
                "1": ("fixture-org/project", "write"),
                "2": ("fixture-org/project", "read"),
            },
            "team_units": {
                "1": {"repo.code": "write", "repo.pulls": "write"},
                "2": {"repo.code": "read", "repo.pulls": "write"},
            },
            "team_patches": [],
            "team_patch_bodies": [],
            "team_names": {
                "1": "fixture-developers",
                "2": "fixture-reviewers",
                "3": "fixture-second-developers",
                "4": "fixture-second-reviewers",
            },
            "patch_fail_teams": set(),
            # Teams whose PATCH applies but then returns 503 (failed-after-commit).
            "fail_after_commit_teams": set(),
            # (team, 1-based PATCH attempt) -> units_map injected after that PATCH applies.
            "inject_after_patch_attempts": {},
            "fail_account_auth": False,
            "on_patch": None,
            "after_patch": None,
            # Teams whose next GET after a PATCH returns 503 (once).
            "get_fail_once_after_patch": set(),
            # (team, 1-based PATCH attempt ordinal) -> return 200 without applying.
            "noop_patch_attempts": set(),
            # (team, attempt) -> apply, then send a truncated body with an
            # inflated Content-Length (client sees IncompleteRead).
            "corrupt_patch_attempts": set(),
            "_corrupt_next_response": False,
            # Called (fixture, team) before a team GET response is built, so
            # a test can land a concurrent write between two client GETs.
            "on_team_get": None,
            "fs_write_failure": False,
            "_patch_attempts": {},
            "_extra": {
                "drift": False,
                "scopes": list(MODULE["SCOPES"]),
                "files": {},
                "dashboard_failure": None,
            },
        }

    def __getattr__(self, name):
        if name == "_state":
            raise AttributeError(name)
        try:
            return self.__dict__["_state"][name]
        except KeyError:
            raise AttributeError(name) from None

    def __setattr__(self, name, value):
        state = self.__dict__.get("_state")
        if state is not None and name in state:
            state[name] = value
        else:
            object.__setattr__(self, name, value)

    @property
    def dashboard_failure(self):
        return self._extra["dashboard_failure"]

    @dashboard_failure.setter
    def dashboard_failure(self, value):
        self._extra["dashboard_failure"] = value

    @property
    def files(self):
        return self._extra["files"]

    @property
    def drift(self):
        return self._extra["drift"]

    @drift.setter
    def drift(self, value):
        self._extra["drift"] = value

    @property
    def scopes(self):
        return self._extra["scopes"]

    @scopes.setter
    def scopes(self, value):
        self._extra["scopes"] = value

    def hermes(self, method, path, data):
        if self.dashboard_failure == "unavailable":
            return 503, {}
        if method == "GET" and path == "/api/profiles":
            return 200, [
                {"name": name, "description": row[0]}
                for name, row in self.profiles.items()
            ]
        if method == "POST" and path.startswith("/api/fs/write-text?profile="):
            if self.fs_write_failure:
                return 503, {}
            self.files[path.split("=", 1)[1], data["path"]] = data["content"]
            return 200, {"ok": True}
        _, env = self.profiles[data["profile"]]
        if method == "POST" and path == "/api/env/reveal":
            return (
                (200, {"value": env[data["key"]]}) if data["key"] in env else (404, {})
            )
        if method == "PUT" and path == "/api/env":
            if self.dashboard_failure == "write":
                return 503, {}
            if data["key"].startswith(("GIT_CONFIG_", "LD_", "DYLD_")):
                return 400, {}  # Hermes' writer denylist refuses these names
            env[data["key"]] = data["value"]
            return 200, {}
        if method == "DELETE" and path == "/api/env":
            return (200, {}) if env.pop(data["key"], None) else (404, {})
        return 404, {}

    def account_endpoint(self, method, path, data, credential):
        login, password = (
            base64.b64decode(credential.removeprefix("Basic ")).decode().split(":")
        )
        if self.accounts.get(login) != password:
            return 401, {}
        if path == "/user":
            if self.fail_account_auth:
                return 401, {}
            return 200, {"login": login, "is_admin": False}
        route = f"/users/{login}/tokens"
        if method == "GET" and path.split("?")[0] == route:
            rows = [
                {
                    "name": row[0],
                    "id": token_id,
                    "token_last_eight": row[2][-8:],
                    "scopes": self.scopes,
                }
                for token_id, row in self.tokens.items()
                if row[1] == login
            ]
            return 200, rows if path.endswith("page=1") else []
        if method == "POST" and path == route:
            if data["scopes"] != MODULE["SCOPES"]:
                return 400, {}
            self.last_token_id += 1
            token_id = self.last_token_id
            value = f"{token_id:040x}"
            self.tokens[token_id] = (data["name"], login, value, data["repositories"])
            return 201, {"id": token_id, "sha1": value}
        if method == "DELETE" and path.startswith(route + "/"):
            return (
                (204, None)
                if self.tokens.pop(int(path.split("/")[-1]), None)
                else (404, {})
            )
        return 404, {}

    def operator(self, method, path, data):
        if path == "/admin/users" and method == "POST":
            self.accounts[data["username"]] = data["password"]
            return 201, {}
        if path.startswith("/users/"):
            return (200, {}) if path.split("/")[2] in self.accounts else (404, {})
        if path == "/repos/fixture-org/probe":
            return 200, {"full_name": "fixture-org/probe", "private": True}
        if path.startswith("/teams/"):
            return self._team(method, path, data)
        return 404, {}

    def _patch_team(self, team, data):
        # Live Forgejo EditTeamOption requires name; reject nameless or
        # misnamed PATCHes instead of accepting them like before.
        if not isinstance(data, dict) or data.get("name") != self.team_names.get(
            team, f"fixture-team-{team}"
        ):
            return 400, {}
        self.team_patch_bodies.append((team, dict(data)))
        self._patch_attempts[team] = self._patch_attempts.get(team, 0) + 1
        if team in self.patch_fail_teams:
            return 503, {}
        if self.on_patch is not None:
            self.on_patch(self, team)
        self.team_patches.append((team, dict(data.get("units_map", {}))))
        if (
            data.get("units_map") is not None
            and (team, self._patch_attempts[team]) not in self.noop_patch_attempts
        ):
            self.team_units[team] = dict(data["units_map"])
            if (team, self._patch_attempts[team]) in self.corrupt_patch_attempts:
                self._corrupt_next_response = True
        if team in self.fail_after_commit_teams:
            # The write landed, but the caller sees a 503.
            return 503, {}
        injected = self.inject_after_patch_attempts.get(
            (team, self._patch_attempts[team])
        )
        if injected is not None:
            self.team_units[team] = dict(injected)
        if self.after_patch is not None:
            self.after_patch(self, team)
        return None

    def _team(self, method, path, data):
        _, _, team, *parts = path.split("/")
        repository, permission = self.teams[team]
        if not parts:
            if method == "GET" and team in self.get_fail_once_after_patch:
                self.get_fail_once_after_patch.discard(team)
                return 503, {}
            if method == "GET" and self.on_team_get is not None:
                self.on_team_get(self, team)
            if method == "PATCH":
                result = self._patch_team(team, data)
                if result is not None:
                    return result
            units = self.team_units.get(team, {})
            return 200, {
                "name": self.team_names.get(team, f"fixture-team-{team}"),
                "permission": permission,
                "includes_all_repositories": self.drift,
                "can_create_org_repo": False,
                "units_map": dict(units) if isinstance(units, dict) else units,
            }
        if parts[0].startswith("repos?"):
            return 200, (
                [{"full_name": repository, "private": True}]
                if path.endswith("page=1")
                else []
            )
        if parts[0] == "members":
            member = (team, parts[1])
            if method == "PUT":
                self.members.add(member)
                return 204, None
            if method == "DELETE":
                self.members.discard(member)
                return 204, None
            return (200, {}) if member in self.members else (404, {})
        return 404, {}

    def request(self, method, path, data, headers):
        if not path.startswith("/api/v1/"):
            if headers.get("X-Hermes-Session-Token") != "synthetic-hermes":
                return 401, {}
            status, result = self.hermes(method, path, data)
            return status, {"profiles": result} if path == "/api/profiles" else result
        path = path.removeprefix("/api/v1")
        credential = headers.get("Authorization", "")
        if credential == "token synthetic-operator":
            return self.operator(method, path, data)
        if credential.startswith("Basic "):
            return self.account_endpoint(method, path, data, credential)
        match = next(
            (row for row in self.tokens.values() if "token " + row[2] == credential),
            None,
        )
        if match is None:
            return 401, {}
        repo = path.removeprefix("/repos/")
        if not any(repo == f"{r['owner']}/{r['name']}" for r in match[3]):
            return 404, {}
        units = [
            level
            for team, (name, level) in self.teams.items()
            if name == repo and (team, match[1]) in self.members
        ]
        if not units:
            return 404, {}
        can_push = "write" in units
        return 200, {
            "full_name": repo,
            "permissions": {"pull": True, "push": can_push, "admin": False},
        }
