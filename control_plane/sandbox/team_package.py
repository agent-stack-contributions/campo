"""Read a team package into the `organization` settings that seed a sandbox.

The package uses Paperclip's Agent Companies format, so one set of files describes a
team for Campo and for Paperclip. Campo reads the files itself instead of calling
Paperclip's `company import`: with managed Hermes agents, the import writes the
instructions while Paperclip still sets up the worker, and some agents lose them
(tested in December 2026: three of five agents). The seed goes through `staffing.hire` and
`staffing.settle`, which wait for the worker first. If Paperclip fixes this, test an
import into a sandbox before replacing this module.

Campo loads the agents and refuses everything else it finds, so nothing gets lost
without a message. It also refuses symbolic links: agents read the instructions, so a
link in a shared package could hand them an unrelated file from the host.
"""

import re
from pathlib import Path
from typing import Any

from control_plane.common.yaml_io import file_ref, mapping, parse_yaml

SCHEMA = "agentcompanies/v1"
SETTINGS_SCHEMA = "paperclip/v1"
SETTINGS = ".paperclip.yaml"
# The two `---` lines and the text after them. The pinned dependencies have no
# frontmatter parser, and this format only needs the split; ruamel.yaml reads the YAML.
FRONTMATTER = re.compile(r"---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)(.*)", re.DOTALL)
# Files about the package, not the team. Finder adds .DS_Store on its own, and a package
# can be a Git checkout. Campo never reads these.
IGNORED = {".DS_Store", ".git", ".gitattributes", ".gitignore", "LICENSE", "README.md"}
COMPANY_FIELDS = {
    "authors",
    "description",
    "homepage",
    "kind",
    "license",
    "name",
    "schema",
    "slug",
    "tags",
    "version",
}
AGENT_FIELDS = COMPANY_FIELDS | {"reportsTo", "title"}
# `metadata` keys in the settings file, and the seed fields they set.
STAFFING_FIELDS = {
    "campoRole": "role",
    "campoSeniority": "seniority",
    "campoModel": "model",
}


def document(path: Path, fields: set[str]) -> tuple[dict[str, Any], str]:
    """Return a package file's YAML header and its Markdown text."""
    try:
        match = FRONTMATTER.fullmatch(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"The team package has no {path.name} at {path}") from None
    if match is None:
        raise ValueError(f"{path} must start with a YAML header between --- lines")
    header = mapping(parse_yaml(match[1], str(path)), fields, str(path))
    if header.get("schema", SCHEMA) != SCHEMA:
        raise ValueError(f"{path} must use the schema {SCHEMA}")
    return header, match[2].strip()


def ensure_contained(path: Path, base: Path) -> Path:
    """Reject symbolic links and verify `path` resolves within `base`."""
    if path.is_symlink():
        raise ValueError(
            f"{path} is a symbolic link. Copy the files into the team package instead."
        )
    try:
        resolved = path.resolve(strict=True)
    except FileNotFoundError:
        raise ValueError(f"The team package has no {path.name} at {path}") from None
    if not resolved.is_relative_to(base):
        raise ValueError(f"{path} resolves outside the team package root {base}")
    return resolved


def ensure_file(path: Path, base: Path) -> Path:
    """Verify `path` is a regular file (not a directory or symlink) inside `base`."""
    resolved = ensure_contained(path, base)
    if not resolved.is_file():
        raise ValueError(f"The team package expects a file at {path}")
    return resolved


def contents(folder: Path, base: Path, allowed: set[str] | None = None) -> list[Path]:
    """List a package folder, refusing links, escapes, and unloaded entries."""
    if not folder.is_symlink() and not folder.is_dir():
        raise ValueError(f"The team package has no folder at {folder}")
    resolved = ensure_contained(folder, base)
    if not resolved.is_dir():
        raise ValueError(f"The team package has no folder at {folder}")
    entries = sorted(path for path in folder.iterdir() if path.name not in IGNORED)
    links = [path.name for path in entries if path.is_symlink()]
    if links:
        raise ValueError(
            f"{folder} contains symbolic links: {', '.join(links)}. "
            "Copy the files into the team package instead."
        )
    unknown = [path.name for path in entries if allowed and path.name not in allowed]
    if unknown:
        raise ValueError(
            f"Campo can't load {', '.join(unknown)} from {folder}. A team package holds "
            f"COMPANY.md, {SETTINGS} and agents/NAME/AGENTS.md. Put what the team needs "
            "in the agent instructions or the first task."
        )
    for entry in entries:
        ensure_contained(entry, base)
    return entries


def agent_files(root: Path) -> tuple[Path, list[Path]]:
    """Check the whole package before reading any of it; return root and agent files."""
    if root.is_symlink():
        raise ValueError(
            f"{root} is a symbolic link. Copy the files into the team package instead."
        )
    if not root.is_dir():
        raise ValueError(f"The team package has no folder at {root}")
    base = root.resolve(strict=True)
    root_entries = {
        path.name for path in contents(root, base, {"COMPANY.md", SETTINGS, "agents"})
    }
    if "COMPANY.md" not in root_entries:
        raise ValueError(f"The team package has no COMPANY.md at {root / 'COMPANY.md'}")
    ensure_file(root / "COMPANY.md", base)
    if SETTINGS in root_entries:
        ensure_file(root / SETTINGS, base)
    folders = contents(root / "agents", base)
    files: list[Path] = []
    for folder in folders:
        agent_entries = {path.name for path in contents(folder, base, {"AGENTS.md"})}
        agent_path = folder / "AGENTS.md"
        if "AGENTS.md" not in agent_entries:
            raise ValueError(f"The team package has no AGENTS.md at {agent_path}")
        files.append(ensure_file(agent_path, base))
    return base, files


def agent_settings(root: Path, base: Path) -> dict[str, Any]:
    path = root / SETTINGS
    if not path.exists() and not path.is_symlink():
        return {}
    ensure_file(path, base)
    raw = mapping(
        parse_yaml(path.read_text(encoding="utf-8"), str(path)),
        {"schema", "agents"},
        SETTINGS,
    )
    if raw.get("schema", SETTINGS_SCHEMA) != SETTINGS_SCHEMA:
        raise ValueError(f"{path} must use the schema {SETTINGS_SCHEMA}")
    agents = raw.get("agents", {})
    if not isinstance(agents, dict):
        raise ValueError(f"{SETTINGS} agents must be a mapping")
    return agents


def peer(slug: str, header: dict[str, Any], text: str, extra: object) -> dict[str, Any]:
    """Translate one agent into the fields of an `organization.peers` entry."""
    label = f"{SETTINGS} agent {slug}"
    # Campo runs each teammate on managed Hermes, so `adapter` only matters to Paperclip.
    values = mapping(extra, {"adapter", "metadata", "permissions", "role"}, label)
    permissions = mapping(
        values.get("permissions", {}), {"canCreateAgents"}, f"{label} permissions"
    )
    staffing = mapping(
        values.get("metadata", {}), set(STAFFING_FIELDS), f"{label} metadata"
    )
    result: dict[str, Any] = {
        "id": slug,
        "name": header.get("name"),
        "instructions": text,
        # Paperclip lets new agents hire unless told otherwise. A shared team should
        # only grow when its author says so.
        "can_hire": permissions.get("canCreateAgents", False),
    }
    if "role" in values:
        result["access"] = values["role"]
    for key, field in STAFFING_FIELDS.items():
        if key in staffing:
            result[field] = staffing[key]
    return result


def managers_first(
    peers: dict[str, dict[str, Any]], managers: dict[str, str], lead: str
) -> list[dict[str, Any]]:
    """Order the team so that each manager exists before its reports are hired."""
    ordered: list[dict[str, Any]] = []
    placed = {lead}
    waiting = dict(managers)
    while waiting:
        ready = [slug for slug, manager in waiting.items() if manager in placed]
        if not ready:
            raise ValueError(
                "These team package agents report to an unknown agent or to each "
                f"other: {', '.join(waiting)}"
            )
        for slug in ready:
            manager = waiting.pop(slug)
            reports_to = "lead" if manager == lead else manager
            ordered.append(peers[slug] | {"reports_to": reports_to})
            placed.add(slug)
    return ordered


def load(root: Path) -> dict[str, Any]:
    base, files = agent_files(root)
    document(ensure_file(root / "COMPANY.md", base), COMPANY_FIELDS)
    extras = agent_settings(root, base)
    peers: dict[str, dict[str, Any]] = {}
    managers: dict[str, str] = {}
    leads: dict[str, dict[str, Any]] = {}
    for path in files:
        header, text = document(path, AGENT_FIELDS)
        slug = path.parent.name
        if header.get("slug", slug) != slug:
            raise ValueError(f"{path} must use its folder name as the slug")
        if not text:
            raise ValueError(f"{path} has no instructions")
        entry = peer(slug, header, text, extras.pop(slug, {}))
        manager = header.get("reportsTo")
        if manager is None:
            leads[slug] = entry
        else:
            peers[slug], managers[slug] = entry, str(manager)
    if extras:
        raise ValueError(
            f"{SETTINGS} names agents without a folder: {', '.join(extras)}"
        )
    if len(leads) != 1:
        raise ValueError("A team package needs one agent without reportsTo: the lead")
    lead, entry = next(iter(leads.items()))
    # Every sandbox already has a lead, Campo Agent. It takes the instructions and keeps
    # its own name and permissions.
    if entry.keys() & set(STAFFING_FIELDS.values()):
        raise ValueError(
            f"{SETTINGS} can't set metadata for the lead {lead}. Every sandbox has a "
            "lead already; choose its model with agent_models.lead."
        )
    if "lead" in peers:
        raise ValueError("Only the agent without reportsTo can use the slug lead")
    return {
        "lead_instructions": entry["instructions"],
        "peers": managers_first(peers, managers, lead),
    }


def resolve(value: object, directory: Path) -> object:
    """Replace `organization: {package: PATH}` with the team it describes."""
    if not isinstance(value, dict) or "package" not in value:
        return value
    if len(value) > 1:
        raise ValueError(
            "organization takes either a package or lead_instructions and peers. "
            "Copy the package and edit it to change the team."
        )
    return load(Path(file_ref(value["package"], directory, "organization.package")))
