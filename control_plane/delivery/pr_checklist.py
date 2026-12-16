"""Validate that a pull request description answers Campo's required checklist items.

GitHub and Forgejo only pre-fill pull request templates in the web UI; pull requests
opened over the API (including by agents) bypass the template. This module enforces
that every pull request records:
1. Existing tools / platform features or open-source libraries checked before writing
   custom code.
2. Manual steps the operator still has to run by hand, and why.
3. Checks / verification actually executed.
"""

import os
import re
import sys
from dataclasses import dataclass

_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_NEXT_SECTION = re.compile(r"(?m)^(?:#{1,6}\s+|-\s+\*\*[^*\n]+:\*\*)")

# Minimum non-whitespace character count for a checklist answer so blank bullets or
# single-word stubs like "N/A" do not silently pass the gate. Adjust and retest
# tests/test_pr_checklist.py if legitimate one-line answers are rejected.
MIN_ANSWER_CHARS = 10


@dataclass(frozen=True)
class Requirement:
    """One required checklist topic and the headings or bullet labels that satisfy it."""

    name: str
    pattern: re.Pattern[str]
    guidance: str


REQUIREMENTS: tuple[Requirement, ...] = (
    Requirement(
        name="Existing tools",
        pattern=re.compile(
            r"(?im)^(?:#{1,6}\s+(?:existing\s+tools|platform\s+features\s+and\s+libraries\s+checked|"
            r"third[- ]party\s+options[^\n]*)"
            r"|[-*]\s+\*\*existing\s+tools:\*\*)",
        ),
        guidance=(
            "Name the existing platform feature or open-source library you checked "
            "before writing custom code, or explain why no existing option fit."
        ),
    ),
    Requirement(
        name="Manual steps",
        pattern=re.compile(
            r"(?im)^(?:#{1,6}\s+(?:manual\s+steps|what\s+does\s+the\s+operator\s+still\s+have\s+to\s+do[^\n]*)"
            r"|[-*]\s+\*\*manual\s+steps:\*\*)",
        ),
        guidance=(
            "State what the operator still has to do by hand and why (or explain why "
            "no manual step is needed)."
        ),
    ),
    Requirement(
        name="Checks",
        pattern=re.compile(
            r"(?im)^(?:#{1,6}\s+(?:checks|verification)"
            r"|[-*]\s+\*\*checks:\*\*)",
        ),
        guidance="List the lint, type, and test commands you ran and their results.",
    ),
)

_TEMPLATE_PROMPT_FRAGMENTS = (
    "what existing platform feature or open-source library did you check",
    "what does the operator still have to do by hand, and why?",
    "which checks did you run (`mise run check`, `mise exec -- pytest -q`)?",
)


def _section_text(body: str, match: re.Match[str]) -> str:
    """Return the answer text following a heading or checklist bullet until the next one."""
    tail = body[match.end() :]
    next_hit = _NEXT_SECTION.search(tail)
    chunk = tail[: next_hit.start()] if next_hit else tail
    return " ".join(chunk.split()).strip()


def validate_pr_body(body: str) -> list[str]:
    """Return a list of missing or empty required checklist sections."""
    cleaned = _HTML_COMMENT.sub("", body or "").strip()
    if not cleaned:
        return [f"Missing `{req.name}`: {req.guidance}" for req in REQUIREMENTS]
    problems: list[str] = []
    for req in REQUIREMENTS:
        match = req.pattern.search(cleaned)
        if match is None:
            problems.append(f"Missing `{req.name}`: {req.guidance}")
            continue
        answer = _section_text(cleaned, match)
        normalized = answer.lower()
        if any(frag in normalized for frag in _TEMPLATE_PROMPT_FRAGMENTS):
            problems.append(f"Unfilled template prompt in `{req.name}`: {req.guidance}")
            continue
        if len(answer) < MIN_ANSWER_CHARS:
            problems.append(
                f"`{req.name}` answer is too short ({len(answer)} chars): {req.guidance}"
            )
    return problems


def main() -> int:
    """Read `PR_BODY` from the environment (or stdin) and exit 1 on missing sections."""
    body = os.environ.get("PR_BODY")
    if body is None:
        body = sys.stdin.read()
    problems = validate_pr_body(body)
    if not problems:
        print(
            "PR checklist OK: Existing tools, Manual steps, and Checks are documented."
        )
        return 0
    print(
        "Pull request description failed Campo checklist validation:", file=sys.stderr
    )
    for problem in problems:
        print(f"- {problem}", file=sys.stderr)
    print(
        "See .github/pull_request_template.md for the required sections.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
