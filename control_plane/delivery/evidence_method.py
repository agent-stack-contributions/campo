"""Report which of a reviewer's tools can open a reference.

Part of the evidence check in `control_plane.delivery.evidence`. A grant shows that
the reviewer's account has access, not that the reviewer has a tool to use it. The
agent record doesn't show an agent's tools, so the lead names them. This never
changes whether a row is readable and never holds a request.
"""

import re
from collections.abc import Sequence

from control_plane.delivery.evidence_forgejo import UNKNOWN, YES

TERMINAL = "terminal"
REPOSITORY = "repository"
DOCUMENTS = "paperclip-documents"
NO_TOOLS = "none"
TOOLS = (TERMINAL, REPOSITORY, DOCUMENTS, NO_TOOLS)

# Kinds of reference, as far as the tools differ in what they open.
FILE = "file"
TREE = "tree"  # a commit or pull request
DOCUMENT = "document"
ISSUE = "issue"  # a Paperclip issue or comment
EXTERNAL = "external"

NOT_CONFIRMED = "not confirmed"
NO_METHOD = "none"
REPORTED = "reviewer-reported"
# The repository tools read files at a commit or PR head, not its diff or discussion.
FILES_ONLY = f"{REPOSITORY} (files only)"

_OPENS = {
    FILE: {TERMINAL: TERMINAL, REPOSITORY: REPOSITORY},
    TREE: {TERMINAL: TERMINAL, REPOSITORY: FILES_ONLY},
    DOCUMENT: {TERMINAL: TERMINAL, DOCUMENTS: DOCUMENTS},
    ISSUE: {TERMINAL: TERMINAL},
}


def reference_kind(
    ref: str,
    forgejo_at: re.Pattern[str],
    forgejo_pull: re.Pattern[str],
    paperclip: re.Pattern[str],
) -> str:
    """The kind of reference for the reading method, or "" when it isn't known."""
    source, _, rest = ref.partition(":")
    if source == "external":
        return EXTERNAL
    if source == "forgejo":
        at = forgejo_at.match(rest)
        if at and at["path"]:
            return FILE
        return TREE if at or forgejo_pull.match(rest) else ""
    match = paperclip.match(rest) if source == "paperclip" else None
    if not match:
        return ""
    return DOCUMENT if match["kind"] == "documents" else ISSUE


def tools_from(names: Sequence[str]) -> frozenset[str] | None:
    """The tools the lead named; empty for `none`, None when the lead named nothing."""
    if not names:
        return None
    tools = frozenset(names)
    unknown = sorted(tools - set(TOOLS))
    if unknown:
        raise ValueError(f"unknown reviewer tools {unknown}; use {list(TOOLS)}")
    if NO_TOOLS in tools and len(tools) > 1:
        raise ValueError("reviewer tool `none` can't be combined with another tool")
    return tools - {NO_TOOLS}


def reading_method(kind: str, readable: str, tools: frozenset[str] | None) -> str:
    """How the reviewer can open a reference, or "" when access already rules it out."""
    if readable not in (YES, UNKNOWN):
        return ""
    if kind == EXTERNAL and readable == YES:
        return REPORTED
    if tools is None or kind not in _OPENS:
        return NOT_CONFIRMED
    methods = [name for tool, name in _OPENS[kind].items() if tool in tools]
    return ", ".join(methods) or NO_METHOD


def method_notes(methods: Sequence[str]) -> list[str]:
    """What the lead should do about the methods in one report."""
    notes = []
    if NO_METHOD in methods:
        notes.append(
            "Warning: none of the reviewer's tools opens the rows with method `none`. "
            "Give the reviewer a tool, attach a packet they can open, or choose "
            "another reviewer."
        )
    if NOT_CONFIRMED in methods:
        notes.append(
            "`Readable` is about the reviewer's account, not their tools. For rows "
            "with method `not confirmed`, check that the reviewer has a tool that "
            "opens them. Name their tools with `--reviewer-tool`."
        )
    if any(REPOSITORY in method for method in methods):
        notes.append(
            "The `repository` tools open only the repositories in their own "
            "configuration. Check that it lists these."
        )
    return notes
