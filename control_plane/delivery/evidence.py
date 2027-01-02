"""Check which evidence an assigned reviewer can open before a review is sent.

For each reference, answers: (1) can the reviewer open it now, and (2) can it be
produced inside the offline sandbox? Reads only using the lead's own tokens, and
also reports the reading method (`--reviewer-tool`, report only, never holds).

Modes: `design` (always sends) and `verify` (holds on `no`, `missing`, or live-host
needs; `unknown` warns and keeps the verdict preliminary).

References: `forgejo:OWNER/REPO#NUMBER`, `@COMMIT`, `@REF:PATH`; `paperclip:ISSUE`,
`/comments/ID`, `/documents/KEY`; `external:PROVIDER:RESOURCE@COMMIT`;
`workspace:PATH`; anything else is `unknown`.
"""

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import quote

from control_plane.clients.forgejo import ForgejoClient
from control_plane.clients.http import ClientError
from control_plane.clients.paperclip import paperclip_from_env
from control_plane.delivery import evidence_method
from control_plane.delivery.evidence_external import ExternalResults, valid_reference
from control_plane.delivery.evidence_forgejo import (
    ERROR,
    NO,
    UNKNOWN,
    Forgejo,
    ForgejoAccess,
)
from control_plane.delivery.evidence_paperclip import ReviewerScope

DESIGN = "design"
VERIFY = "verify"

# Whether the reviewer can open a reference: YES, NO, UNKNOWN (from the Forgejo
# module) or MISSING.
MISSING = "missing"
FORBIDDEN: Any = object()

# What a reference may need that the offline sandbox doesn't have. The sandbox has
# no Docker daemon, no VM tools such as `limactl`, no real host and no internet.
HOST_NEEDS = frozenset({"docker", "vm", "host", "internet"})

_FORGEJO_PULL = re.compile(r"^(?P<repo>[\w.-]+/[\w.-]+)#(?P<number>\d+)$")
_FORGEJO_AT = re.compile(
    r"^(?P<repo>[\w.-]+/[\w.-]+)@(?P<ref>[^:\s]+)(?::(?P<path>.+))?$"
)
_PAPERCLIP = re.compile(
    r"^(?P<issue>[\w-]+)(?:/(?P<kind>comments|documents)/(?P<item>[\w.-]+))?$"
)

Paperclip = Callable[..., Any]


@dataclass(frozen=True)
class Evidence:
    """One reference the reviewer needs, with its owner and live-host needs."""

    ref: str
    owner: str = ""
    needs: tuple[str, ...] = ()


@dataclass(frozen=True)
class Row:
    """What the check found for one reference."""

    ref: str
    readable: str
    offline: bool
    owner: str = ""
    reason: str = ""
    # Which of the reviewer's tools opens it; "" when access already rules it out.
    method: str = ""


@dataclass(frozen=True)
class Report:
    """All rows for one review request and what the lead may do next."""

    mode: str
    task: str
    reviewer: str
    rows: tuple[Row, ...] = ()

    @property
    def holding(self) -> tuple[Row, ...]:
        """Rows that stop a verification request from going out."""
        return tuple(
            row for row in self.rows if row.readable in (NO, MISSING) or not row.offline
        )

    @property
    def unknown(self) -> tuple[Row, ...]:
        return tuple(row for row in self.rows if row.readable == UNKNOWN)

    @property
    def dispatch(self) -> bool:
        """True when the lead may send the review now.

        A design request always goes out. A verification request goes out unless a
        row holds it. `unknown` rows only warn.
        """
        return self.mode == DESIGN or not self.holding

    @property
    def preliminary(self) -> bool:
        """True while any row is open, so the reviewer's verdict can't be final."""
        return bool(self.holding or self.unknown)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "task": self.task,
            "reviewer": self.reviewer,
            "dispatch": self.dispatch,
            "preliminary": self.preliminary,
            "rows": [asdict(row) for row in self.rows],
        }


def _require_ref(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Each evidence reference must be a non-empty string.")
    # Preserve whitespace on external references so validation can reject it.
    return raw if raw.lstrip().startswith("external:") else raw.strip()


def evidence_from(data: Any) -> list[Evidence]:
    """Read evidence from a JSON list, or an object with an `evidence` list.

    Each item is a reference string or an object with `ref`, and optionally
    `owner` and `needs` (a list drawn from HOST_NEEDS).
    """
    items = data.get("evidence", []) if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError("Expected a list of evidence references.")
    found = []
    for item in items:
        if isinstance(item, str):
            found.append(Evidence(_require_ref(item)))
            continue
        if not isinstance(item, dict):
            raise ValueError("Each evidence item must be a string or object.")
        ref = _require_ref(item.get("ref"))
        raw_needs = item.get("needs", [])
        if not isinstance(raw_needs, list) or not all(
            isinstance(need, str) for need in raw_needs
        ):
            raise ValueError("`needs` must be a list of strings.")
        needs = tuple(need.strip().lower() for need in raw_needs)
        unknown_needs = sorted(set(needs) - HOST_NEEDS)
        if unknown_needs:
            raise ValueError(
                f"Unknown `needs` {unknown_needs}; use {sorted(HOST_NEEDS)}."
            )
        raw_owner = item.get("owner")
        if raw_owner is None:
            owner = ""
        elif not isinstance(raw_owner, str):
            raise ValueError("`owner` must be a string.")
        else:
            owner = raw_owner.strip()
        found.append(Evidence(ref, owner, needs))
    return found


def forgejo_login(agent_id: str) -> str:
    """The Forgejo account of a managed agent: "pc-" plus its UUID without hyphens."""
    return "pc-" + agent_id.replace("-", "").lower()


def _get(call: Paperclip, path: str) -> Any:
    """GET a Paperclip path: body, None on 404, `FORBIDDEN` on 403, else `ERROR`."""
    try:
        return call(path)
    except ClientError as error:
        if error.status == 404:
            return None
        if error.status == 403:
            return FORBIDDEN
        return ERROR


def _forgejo_owner(data: dict[str, Any]) -> str:
    user = data.get("user") or data.get("author") or {}
    return str(user.get("login", "")) if isinstance(user, dict) else ""


def _join(first: str, second: str) -> str:
    return f"{first}; {second}" if first else second


class Checker:
    """Answers each row from the lead's own view of Forgejo and Paperclip."""

    def __init__(
        self,
        *,
        paperclip: Paperclip,
        forgejo: Forgejo | None,
        reviewer: str,
        task: str,
        login: str = "",
    ) -> None:
        self.paperclip = paperclip
        self.reviewer = reviewer
        self.forgejo = (
            None
            if forgejo is None
            else ForgejoAccess(forgejo, login or forgejo_login(reviewer))
        )
        agent = paperclip(f"/api/agents/{quote(reviewer, safe='')}")
        issue = paperclip(f"/api/issues/{quote(task, safe='')}")
        self.scope = ReviewerScope.from_records(reviewer, agent, issue)
        self.task = self.scope.task

    def external_results(self) -> ExternalResults:
        return ExternalResults(
            lambda path: _get(self.paperclip, path),
            self.scope.issue["id"],
            self.reviewer,
        )

    def row(self, item: Evidence, external: ExternalResults | None = None) -> Row:
        ref = item.ref
        if ref.lstrip().startswith("external:"):
            owner = ""
            if valid_reference(ref):
                readable, reason = (external or self.external_results()).access(ref)
            else:
                ref = "external:[redacted]"
                readable, reason = (
                    UNKNOWN,
                    "unsafe external reference or missing full commit",
                )
        else:
            readable, owner, reason = self._readable(ref)
        host = sorted(set(item.needs) & HOST_NEEDS)
        if host:
            note = f"needs {', '.join(host)}: move to host qualification"
            reason = _join(reason, note)
        return Row(ref, readable, not host, item.owner or owner, reason)

    def _readable(self, ref: str) -> tuple[str, str, str]:
        kind, _, rest = ref.partition(":")
        if kind == "workspace":
            note = "another agent's workspace is never readable; share a packet"
            return NO, "", note
        if kind == "paperclip":
            return self._paperclip(rest)
        if kind == "forgejo":
            return self._forgejo(rest)
        return UNKNOWN, "", "this kind of reference can't be checked"

    def _paperclip(self, rest: str) -> tuple[str, str, str]:
        match = _PAPERCLIP.match(rest)
        if not match:
            return UNKNOWN, "", "not a Paperclip reference this check knows"
        issue = _get(self.paperclip, f"/api/issues/{quote(match['issue'], safe='')}")
        if issue is None:
            return MISSING, "", "the issue doesn't exist"
        if issue is FORBIDDEN:
            return (
                UNKNOWN,
                "",
                "the lead's Paperclip key can't see this issue (HTTP 403)",
            )
        if issue is ERROR:
            return UNKNOWN, "", "Paperclip didn't answer"
        owner = str(issue.get("assigneeAgentId") or issue.get("assigneeUserId") or "")
        if match["kind"]:
            path = (
                f"/api/issues/{quote(str(issue['id']), safe='')}/"
                f"{match['kind']}/{quote(match['item'], safe='')}"
            )
            item = _get(self.paperclip, path)
            if item is None:
                return MISSING, owner, f"no such {match['kind'][:-1]} on the issue"
            if item is FORBIDDEN or item is ERROR:
                readable, reason = self.scope.access(issue, match["kind"])
                if readable == NO:
                    return NO, owner, reason
                note = (
                    f"the lead's Paperclip key can't see this {match['kind'][:-1]} "
                    "(HTTP 403)"
                    if item is FORBIDDEN
                    else "Paperclip didn't answer"
                )
                return UNKNOWN, owner, note
            owner = str(
                item.get("authorAgentId")
                or item.get("authorUserId")
                or item.get("createdByAgentId")
                or item.get("createdByUserId")
                or owner
            )
        readable, reason = self.scope.access(issue, match["kind"] or "")
        return readable, owner, reason

    def _forgejo(self, rest: str) -> tuple[str, str, str]:
        if self.forgejo is None:
            return UNKNOWN, "", "no Forgejo URL or token was given"
        pull = _FORGEJO_PULL.match(rest)
        at = _FORGEJO_AT.match(rest)
        if pull:
            repo = pull["repo"]
            unit = "repo.pulls"
            path = f"/repos/{repo}/pulls/{pull['number']}"
        elif at and at["path"]:
            repo = at["repo"]
            unit = "repo.code"
            ref = quote(at["ref"], safe="")
            path = f"/repos/{repo}/contents/{quote(at['path'])}?ref={ref}"
        elif at:
            repo = at["repo"]
            unit = "repo.code"
            path = f"/repos/{repo}/git/commits/{quote(at['ref'], safe='')}"
        else:
            return UNKNOWN, "", "not a Forgejo reference this check knows"
        found = self.forgejo.get(path)
        if found is None:
            return MISSING, "", "it doesn't exist or the lead can't see it"
        if found is ERROR:
            return UNKNOWN, "", "Forgejo didn't answer"
        readable, reason = self.forgejo.access(repo, unit=unit)
        owner = _forgejo_owner(found) if isinstance(found, dict) else ""
        return readable, owner, reason


def check(
    checker: Checker,
    mode: str,
    evidence: Iterable[Evidence],
    tools: frozenset[str] | None = None,
) -> Report:
    """Build the report for one review request; `tools` names reviewer tools."""
    if mode not in (DESIGN, VERIFY):
        raise ValueError(f"mode must be {DESIGN} or {VERIFY}")
    external = checker.external_results()
    rows = tuple(checker.row(item, external) for item in evidence)
    # Add the method once the rows are final, so it can't change an answer.
    rows = tuple(
        replace(
            row,
            method=evidence_method.reading_method(
                evidence_method.reference_kind(
                    row.ref, _FORGEJO_AT, _FORGEJO_PULL, _PAPERCLIP
                ),
                row.readable,
                tools,
            ),
        )
        for row in rows
    )
    return Report(mode, checker.task, checker.reviewer, rows)


def markdown(report: Report) -> str:
    """A short table a lead can paste on the review task."""
    lines = [
        f"Evidence check for {report.task} ({report.mode} mode), "
        f"reviewer {report.reviewer}.",
        "",
        "| Reference | Readable | Offline | Owner | Method | Note |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    lines.extend(
        f"| `{row.ref}` | {row.readable} | {'yes' if row.offline else 'no'} | "
        f"{row.owner or '-'} | {row.method or '-'} | {row.reason or '-'} |"
        for row in report.rows
    )
    lines.append("")
    if report.mode == DESIGN:
        lines.append(
            "Send the design request now. The reviewer can plan with what they can read."
        )
    elif report.dispatch:
        lines.append("Send the verification request now.")
    else:
        lines.append(
            "Don't send the verification request yet. Each owner above attaches a "
            f"minimal scoped packet to {report.task}, or the row moves to host "
            "qualification. Then run this check again and resume verification "
            "on the same task. Don't open a new review task."
        )
    if report.preliminary:
        lines.append("Any verdict stays preliminary until every row is settled.")
    if report.unknown:
        lines.append(
            "Warning: some rows are `unknown`. They don't stop the request, "
            "but they are never treated as readable."
        )
    lines.extend(evidence_method.method_notes([row.method for row in report.rows]))
    return "\n".join(lines) + "\n"


def forgejo_settings_missing(git_url: str, token: str, token_env: str) -> str:
    """Name what is missing to reach Forgejo, or "" when both are set."""
    gaps = []
    if not git_url:
        gaps.append("--git-url is missing")
    if not token:
        gaps.append(f"the token in {token_env} is missing")
    return " and ".join(gaps)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the check. Exit 0: send the review. 1: hold it. 2: the check failed."""
    parser = argparse.ArgumentParser(
        prog="campo delivery evidence-check",
        description="Check which evidence a reviewer can open before a review.",
    )
    parser.add_argument("--reviewer", required=True, help="reviewer's agent ID")
    parser.add_argument("--task", required=True, help="the review task, e.g. CAM-12")
    parser.add_argument("--mode", required=True, choices=(DESIGN, VERIFY))
    parser.add_argument("--evidence", help="JSON file listing evidence references")
    parser.add_argument(
        "--ref", action="append", default=[], help="one evidence reference"
    )
    parser.add_argument(
        "--reviewer-login", default="", help="reviewer's Forgejo login if not pc-<id>"
    )
    parser.add_argument(
        "--reviewer-tool",
        action="append",
        default=[],
        choices=evidence_method.TOOLS,
        help="a tool the reviewer has; repeat for more, `none` for no reading tool",
    )
    parser.add_argument("--git-url", default="", help="Forgejo origin")
    # Tokens come from the environment so they never appear on a command line.
    parser.add_argument(
        "--token-env",
        default="CAMPO_FORGEJO_TOKEN",
        help="environment variable holding the lead's Forgejo token",
    )
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    args = parser.parse_args(argv)
    try:
        items = [Evidence(_require_ref(ref)) for ref in args.ref]
        if args.evidence:
            items += evidence_from(json.loads(Path(args.evidence).read_text()))
        if not items:
            raise ValueError("give at least one --ref or an --evidence file")
        token = os.environ.get(args.token_env, "")
        missing = forgejo_settings_missing(args.git_url, token, args.token_env)
        if (
            missing
            and args.mode == VERIFY
            and any(item.ref.startswith("forgejo:") for item in items)
        ):
            raise ValueError(
                f"verify mode has Forgejo references but {missing}; "
                "give both so they can be checked"
            )
        forgejo = None if missing else ForgejoClient(args.git_url, token)
        checker = Checker(
            paperclip=paperclip_from_env(),
            forgejo=forgejo,
            reviewer=args.reviewer,
            task=args.task,
            login=args.reviewer_login,
        )
        report = check(
            checker, args.mode, items, evidence_method.tools_from(args.reviewer_tool)
        )
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        print(f"evidence check failed: {error}", file=sys.stderr)
        return 2
    if args.format == "json":
        json.dump(report.as_dict(), sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(markdown(report))
    return 0 if report.dispatch else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
