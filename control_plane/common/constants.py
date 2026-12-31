"""Shared domain constants, slug validation, check results, and operating rules."""

import os
import re
from dataclasses import dataclass
from pathlib import Path

# DNS labels allow at most 63 octets. These ASCII slugs can be used as DNS/host
# labels; exceeding that limit breaks name resolution. Run
# tests/test_sandbox_model_selection.py and tests/test_sandbox_preflight.py before
# changing this shared rule.
SLUG_MAX_LENGTH = 63
SLUG = re.compile(rf"[a-z0-9][a-z0-9-]{{0,{SLUG_MAX_LENGTH - 1}}}")
SENIORITIES = ("junior", "standard", "senior")

# Canonical Paperclip agent metadata keys owned by Campo.
IDENTITY = "campoIdentity"
ROLE = "campoRole"
SENIORITY = "campoSeniority"
MODEL = "campoModel"
RETIRED = "campoRetired"
PAUSE_REASON = "campoPauseReason"
RESUMES_AT = "campoResumesAt"


@dataclass(frozen=True)
class CheckResult:  # pylint: disable=too-many-instance-attributes
    """One doctor/preflight check outcome shared by sandbox and host diagnostics."""

    component: str
    check: str
    ok: bool
    detail: str
    fix: str = ""
    skipped: bool = False
    warning: bool = False


REUSE_RULES = (
    "## Use existing tools before writing custom code\n\n"
    "- Before writing new code, check what the platform, framework, runtime, or a "
    "proven permissively licensed open-source library already provides.\n"
    "- Do not reimplement capabilities that an existing tool or library covers unless "
    "you document why the existing option does not fit, both in the pull request and "
    "next to the code.\n"
    "- Every pull request must answer three items: Existing tools (what you checked), "
    "Manual steps (what the operator still has to do by hand, and why), and Checks "
    "(exact commands run and results).\n"
    "- Stop patching the same custom workaround on its second fix within a week; open "
    "a simplification task to move the behavior to the platform or a library instead."
)

WRITING_RULES = (
    "## Write in plain English\n\n"
    "- Write task comments, pull requests, and docs in short sentences using everyday "
    "words instead of dense internal shorthand.\n"
    "- Explain project-specific terms and acronyms on first use.\n"
    "- Once you check out a repository, read its `AGENTS.md` and glossary and run its "
    "checks (including Vale when configured) before opening a pull request."
)


def validate_slug(value: object, label: str) -> str:
    """Validate that `value` matches Campo's canonical lowercase slug format."""
    if not isinstance(value, str) or not SLUG.fullmatch(value):
        raise ValueError(
            f"{label} must match ^[a-z0-9][a-z0-9-]{{0,{SLUG_MAX_LENGTH - 1}}}$"
        )
    return value


def xdg_state_dir(kind: str, name: str) -> Path:
    """Return `$XDG_STATE_HOME/campo/<kind>/<name>` (default `~/.local/state/campo/...`)."""
    base = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    return base / "campo" / kind / name


def xdg_config_dir() -> Path:
    """Return `$XDG_CONFIG_HOME/campo` (default `~/.config/campo`)."""
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "campo"
