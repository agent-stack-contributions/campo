"""Campo operating rules, role briefs, and Hermes skills for connected hosts.

Keeps connected-host deployments aligned with Campo's reference sandbox discipline
(reuse before custom code, plain English, four-lens independent review, and clean
Paperclip task reporting) without importing `control_plane.sandbox`.
"""

from pathlib import Path

from control_plane.host.config import HermesProfile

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

ROLE_BRIEFS: dict[str, str] = {
    "lead": (
        "## Lead responsibilities\n\n"
        "- Use Paperclip (`PAPERCLIP_API_URL` and `PAPERCLIP_API_KEY`) to break goals "
        "into clear tasks, assign implementation and review to separate teammates, and "
        "track outcomes.\n"
        "- Include `X-Paperclip-Run-Id` on Paperclip writes during an assigned run and "
        "keep credentials out of logs and comments.\n"
        "- Escalate consequential trade-offs or missing authority to the operator."
    ),
    "reviewer": (
        "## Independent review checklist\n\n"
        "Before approving any pull request, verify four lenses:\n"
        "1. Failure modes and boundaries: partial failures, boundary inputs, and tests "
        "exercising the real path rather than masking bugs with mocks.\n"
        "2. Rationale for non-obvious limits and defaults: require an inline comment "
        "beside any new timeout, cap, default permission, threshold, or flag stating "
        "the constraint, what breaks if exceeded, and what to retest.\n"
        "3. Real-path evidence and green checks: verify CI/docs checks pass and "
        "external-service or container changes include executed evidence.\n"
        "4. Reuse before custom code: verify the pull request names which existing "
        "platform features or open-source libraries were checked, and request "
        "simplification if custom code reinvents an existing capability without a "
        "documented constraint."
    ),
    "engineer": (
        "## Engineering workflow\n\n"
        "- Work on a dedicated feature branch and keep commits focused and verifiable.\n"
        "- Run the repository's lint, type, doc, and test checks before opening a pull "
        "request.\n"
        "- Report task progress and blockers clearly on the assigned Paperclip issue."
    ),
}

DEFAULT_ROLE_BRIEF = ROLE_BRIEFS["engineer"]

PAPERCLIP_SKILL_MD = """---
name: campo-paperclip
description: Inspect and update assigned Paperclip tasks using the native REST API.
---

# Paperclip task reporting

Use the native Paperclip REST API at `$PAPERCLIP_API_URL` with `Authorization: Bearer $PAPERCLIP_API_KEY`.

- Always include `-H "X-Paperclip-Run-Id: $PAPERCLIP_RUN_ID"` on writes (`POST` / `PATCH`) made during an assigned run.
- Never print `$PAPERCLIP_API_KEY` or other secrets into task comments, pull requests, or logs.
- Common operations:
  - Read an issue: `GET $PAPERCLIP_API_URL/api/issues/{issueId}`
  - Post a status comment: `POST $PAPERCLIP_API_URL/api/issues/{issueId}/comments` with `{"body": "..."}`
  - Update issue status (`in_progress`, `in_review`, `done`, `blocked`): `PATCH $PAPERCLIP_API_URL/api/issues/{issueId}` with `{"status": "..."}`
  - Create a subtask (leads): `POST $PAPERCLIP_API_URL/api/companies/{companyId}/issues` with `projectId`, `parentId`, and `assigneeAgentId`
"""

QUALITY_SKILL_MD = """---
name: campo-quality
description: Apply Campo's reuse-first, plain-English, and four-lens review discipline.
---

# Campo quality and reuse checklist

Before writing code:
1. Check native platform features and proven permissively licensed open-source libraries first.
2. Record why any remaining custom code was necessary right next to non-obvious limits or defaults.
3. Read the target repository's `AGENTS.md`, `CONTRIBUTING.md`, and glossary.

Before opening a pull request:
1. Run the repository's formatter, linter, type checker, tests, and Vale docs check.
2. Answer all three required checklist items in the pull request description:
   - **Existing tools:** platform features or open-source libraries checked.
   - **Manual steps:** anything the operator still has to do by hand, and why.
   - **Checks:** exact commands run and pass counts.
"""


def compose_soul(profile: HermesProfile, *, include_campo_rules: bool) -> str:
    """Build a profile's `SOUL.md` from its custom instructions and Campo discipline."""
    sections: list[str] = []
    if profile.instructions:
        sections.append(profile.instructions.strip())
    if include_campo_rules:
        role_brief = ROLE_BRIEFS.get(profile.role, DEFAULT_ROLE_BRIEF)
        sections.extend([role_brief, REUSE_RULES, WRITING_RULES])
    if not sections:
        return ""
    return "\n\n".join(sections) + "\n"


def write_host_skills(skills_root: Path) -> Path:
    """Materialize Campo's native Hermes skills directory (`skills.external_dirs`).

    Relies on Hermes supporting `skills.external_dirs` (verified against the pinned
    `CAMPO_HERMES_MANAGED_IMAGE` in `components/build/pins.env` and `hermes skills list`).
    If an older or upgraded Hermes release drops or renames `skills.external_dirs`, these
    skills silently fail to load; run `hermes skills list` and `tools.skills_tool.skill_view`
    against the pinned image before changing the directory layout or bumping Hermes.
    """
    skills_root.mkdir(parents=True, exist_ok=True)
    # Skills hold no secrets; keep them traversable and readable across UID boundaries
    # when bind-mounted read-only into `runtime: container` Hermes profiles.
    skills_root.chmod(0o755)
    files = {
        skills_root / "campo-paperclip" / "SKILL.md": PAPERCLIP_SKILL_MD,
        skills_root / "campo-quality" / "SKILL.md": QUALITY_SKILL_MD,
    }
    for path, content in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.parent.chmod(0o755)
        path.write_text(content, encoding="utf-8")
        path.chmod(0o644)
    return skills_root
