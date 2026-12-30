"""Create one Paperclip task for each approved GitHub issue.

Run by a timer on the host: `python -m control_plane.intake.github_sync CONFIG`.
Every skipped issue is logged with a reason code.
"""

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import yaml

from control_plane import ownership as ownership_policy
from control_plane.clients.http import ClientError, JsonClient
from control_plane.clients.paperclip import PaperclipClient
from control_plane.intake.github_filter import QUERY, Policy, refusal

# 50 issues a page, so 5,000 open issues. Past that nothing is picked up, and the
# run fails loudly instead of acting on part of the list.
MAX_PAGES = 100
# A day covers a maintainer who reads in the morning and labels in the evening.
DEFAULT_QUIET_HOURS = 24
# Never zero: zero would accept a stranger's edit made just before the label.
MIN_QUIET_HOURS = 1
# One year. A longer wait only switches the label rule off, and a very large number
# overflows the date arithmetic.
MAX_QUIET_HOURS = 8760
TRIAGE = Path(__file__).with_name("triage.md")

Call = Callable[..., Any]


class Refused(RuntimeError):
    """The whole run stops. The message starts with a reason code."""


@dataclass(frozen=True)
class Config:  # pylint: disable=too-many-instance-attributes
    repository: str  # owner/name
    github_url: str
    policy: Policy
    paperclip_url: str
    company_id: str
    project_id: str | None
    assignee_agent_id: str
    ownership: dict[str, Any] | None = None


def _ids(value: Any) -> frozenset[int]:
    if not isinstance(value, list) or any(type(item) is not int for item in value):
        raise Refused("bad_config: user IDs must be a list of numbers")
    return frozenset(value)


def parse_config(data: Any) -> Config:
    known = {
        "repository",
        "github_url",
        "maintainer_ids",
        "field_filing_ids",
        "approval_label",
        "quiet_hours",
        "paperclip",
        "ownership",
    }
    if not isinstance(data, dict) or set(data) - known:
        raise Refused("bad_config: unknown or missing settings")
    maintainers = _ids(data.get("maintainer_ids") or [])
    if not maintainers:
        raise Refused("empty_allowlist: maintainer_ids is empty or missing")
    if maintainers & _ids(data.get("field_filing_ids") or []):
        raise Refused("bad_config: a field filing account is on the allowlist")
    label = data.get("approval_label")
    quiet = data.get("quiet_hours", DEFAULT_QUIET_HOURS)
    repository = data.get("repository")
    paperclip = data.get("paperclip")
    if not isinstance(label, str) or not label.strip():
        raise Refused("bad_config: approval_label is required")
    if type(quiet) not in (int, float) or not (
        MIN_QUIET_HOURS <= quiet <= MAX_QUIET_HOURS
    ):
        raise Refused(
            "bad_config: quiet_hours must be from "
            f"{MIN_QUIET_HOURS} to {MAX_QUIET_HOURS}"
        )
    if not isinstance(repository, str) or not re.fullmatch(
        r"[\w.-]+/[\w.-]+", repository
    ):
        raise Refused("bad_config: repository must be owner/name")
    if not isinstance(paperclip, dict) or not all(
        isinstance(paperclip.get(key), str) and paperclip[key]
        for key in ("url", "company_id", "assignee_agent_id")
    ):
        raise Refused(
            "bad_config: paperclip needs url, company_id and assignee_agent_id"
        )
    return Config(
        repository=repository,
        github_url=str(data.get("github_url") or "https://api.github.com"),
        policy=Policy(maintainers, label.strip(), timedelta(hours=quiet)),
        paperclip_url=paperclip["url"],
        company_id=paperclip["company_id"],
        project_id=paperclip.get("project_id"),
        assignee_agent_id=paperclip["assignee_agent_id"],
        ownership=ownership_policy.parse(data.get("ownership")),
    )


def fetch_issues(github: Call, config: Config) -> list[Any]:
    """Return every open issue, or raise: a partial list is never used."""
    return list(_pages(github, config))


def _pages(github: Call, config: Config) -> Iterator[Any]:
    owner, name = config.repository.split("/")
    after = None
    for _ in range(MAX_PAGES):
        reply = github(
            "/graphql",
            {
                "query": QUERY,
                "variables": {
                    "owner": owner,
                    "name": name,
                    "after": after,
                },
            },
        )
        try:
            if reply.get("errors"):
                raise Refused("api_error: GitHub returned errors")
            issues = reply["data"]["repository"]["issues"]
            nodes, page = issues["nodes"], issues["pageInfo"]
            more, after = page["hasNextPage"], page["endCursor"]
        except (AttributeError, KeyError, TypeError) as error:
            raise Refused("missing_field: unexpected GitHub response") from error
        if not isinstance(nodes, list) or type(more) is not bool:
            raise Refused("missing_field: unexpected GitHub response")
        yield from nodes
        if not more:
            return
        if not after:
            raise Refused("truncated_result: next page has no cursor")
    raise Refused("truncated_result: too many open issues")


def _description(config: Config, number: int, title: str, body: str) -> str:
    # A fence longer than any in the text keeps the issue inside the quote.
    longest = max((len(run) for run in re.findall(r"`+", title + body)), default=0)
    fence = "`" * max(3, longest + 1)
    return (
        f"{TRIAGE.read_text()}\n"
        f"## GitHub issue {config.repository}#{number}\n\n"
        f"{fence}text\nTitle: {title}\n\n{body}\n{fence}\n"
    )


def _save(path: Path, state: dict[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True))
    temporary.replace(path)


def _reply(value: Any, key: str) -> dict[str, Any]:
    """Return a Paperclip reply that names its `key`, or fail this delivery."""
    if not isinstance(value, dict) or not isinstance(value.get(key), str):
        raise TypeError(f"unexpected Paperclip reply: no {key}")
    return value


def _update(paperclip: Call, task: str, fields: dict[str, str]) -> None:
    current = _reply(paperclip(f"/api/issues/{task}"), "status")
    change = {
        **fields,
        "comment": "The approved GitHub issue text changed. The description is updated.",
    }
    # A closed or waiting task goes back to the Lead. Running work is left alone.
    if current["status"] in ("done", "cancelled", "blocked"):
        change["status"] = "todo"
    _reply(paperclip(f"/api/issues/{task}", change, "PATCH"), "id")


def _digest(title: str, body: str) -> str:
    return hashlib.sha256(json.dumps([title, body]).encode()).hexdigest()


def _check_ownership(
    paperclip: Call,
    config: Config,
    issue: Mapping[str, Any],
    state: dict[str, Any],
) -> ownership_policy.Decision | None:
    if config.ownership is None:
        return None
    team = str(config.ownership.get("team") or "")
    decision = ownership_policy.check(
        paperclip,
        config.ownership,
        issue,
        team,
        repository=config.repository,
    )
    if decision.status != ownership_policy.ALLOW:
        return decision
    record = state.get(f"{config.repository}#{issue.get('number')}")
    if not record or record.get("hash") == _digest(issue["title"], issue["body"]):
        return decision
    # Re-read the existing Paperclip task before an update so another team's
    # claim or active linked work on that task blocks the PATCH.
    task_path = ownership_policy.issue_path(record.get("task"))
    if task_path is None:
        return ownership_policy.Decision(
            ownership_policy.UNCERTAIN,
            team,
            ("ownership_evidence_unavailable",),
            ("invalid_reference",),
        )
    try:
        existing = paperclip(task_path)
        if not isinstance(existing, dict):
            raise ValueError("Paperclip task read did not return an object")
    except Exception:
        return ownership_policy.Decision(
            ownership_policy.UNCERTAIN,
            team,
            ("ownership_evidence_unavailable",),
            ("task",),
        )
    return ownership_policy.check(
        paperclip,
        config.ownership,
        existing,
        team,
        repository=config.repository,
    )


def deliver(paperclip: Call, config: Config, issue: Any, state: dict[str, Any]) -> str:
    number, title, body = issue["number"], issue["title"], issue["body"]
    key = f"{config.repository}#{number}"
    digest = _digest(title, body)
    record = state.get(key)
    if record and record["hash"] == digest:
        return "unchanged"
    fields = {
        "title": f"GitHub #{number}: {title}",
        "description": _description(config, number, title, body),
    }
    if record:
        _update(paperclip, record["task"], fields)
        task, outcome = record["task"], "updated"
    else:
        payload = {
            **fields,
            "status": "todo",
            "assigneeAgentId": config.assignee_agent_id,
            # Covers a crash before the state is saved. Paperclip keeps keys 7 days.
            "idempotencyKey": f"campo-github-intake:{key}",
        }
        if config.project_id:
            payload["projectId"] = config.project_id
        path = f"/api/companies/{config.company_id}/issues"
        created = _reply(paperclip(path, payload), "id")
        task, outcome = created["id"], "created"
        # The key may have returned a task made from earlier text.
        if created.get("description") != fields["description"]:
            _update(paperclip, task, fields)
    state[key] = {"task": task, "hash": digest}
    return outcome


def run(config: Config, github: Call, paperclip: Call, state_file: Path) -> int:
    """Pick up approved issues. Return the number of failed deliveries."""
    # A damaged state file raises: starting over would create every task again.
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    failures = 0
    for issue in fetch_issues(github, config):
        number = issue.get("number") if isinstance(issue, dict) else None
        reason = refusal(issue, config.policy)
        if reason:
            print(f"issue={number} skipped reason={reason}")
            continue
        decision = _check_ownership(paperclip, config, issue, state)
        if decision is not None and decision.status != ownership_policy.ALLOW:
            print(
                f"issue={number} skipped reason=ownership_{decision.status} "
                + decision.private(),
                file=sys.stderr,
            )
            continue
        try:
            outcome = deliver(paperclip, config, issue, state)
        except (ClientError, KeyError, TypeError) as error:
            print(f"issue={number} failed reason=paperclip_error {error}")
            failures += 1
            continue
        _save(state_file, state)
        task = state[f"{config.repository}#{number}"]["task"]
        print(f"issue={number} {outcome} task={task}")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument(
        "--state-dir", type=Path, default=os.environ.get("STATE_DIRECTORY")
    )
    args = parser.parse_args(argv)
    try:
        if args.state_dir is None:
            raise Refused("bad_config: pass --state-dir or set STATE_DIRECTORY")
        config = parse_config(yaml.safe_load(args.config.read_text()))
        github_token = os.environ.get("CAMPO_INTAKE_GITHUB_TOKEN")
        paperclip_key = os.environ.get("CAMPO_INTAKE_PAPERCLIP_KEY")
        if not github_token or not paperclip_key:
            raise Refused("bad_config: a credential variable is not set")
        args.state_dir.mkdir(parents=True, exist_ok=True)
        github = JsonClient(config.github_url, auth_header=f"Bearer {github_token}")
        failures = run(
            config,
            github.call,
            PaperclipClient(config.paperclip_url, paperclip_key).call,
            args.state_dir / "github-intake.json",
        )
    except (Refused, ClientError, OSError, ValueError, yaml.YAMLError) as error:
        kind = "api_error: " if isinstance(error, ClientError) else ""
        print(f"nothing picked up reason={kind}{error}", file=sys.stderr)
        return 1
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
