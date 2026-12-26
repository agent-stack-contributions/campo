"""Filesystem-only audit of a scratch checkout's git config.

No git command runs here: a copy's config may define filters,
fsmonitor, hooks or includes that execute programs, and those
programs can read a token from a parent process's /proc environ
even when git itself is given a clean environment. So config
files are read and allowlisted before any git invocation.
"""

import re
from pathlib import Path

_SAFE_CORE_KEYS = {
    "repositoryformatversion",
    "filemode",
    "bare",
    "logallrefupdates",
    "ignorecase",
    "symlinks",
    "trustctime",
    "preloadindex",
}
_SECTION_RE = re.compile(
    r'^\s*\[([A-Za-z0-9][A-Za-z0-9.-]*)(?:[ \t]+"((?:\\.|[^"\\])*)")?\][ \t]*(?:[;#].*)?$'
)
_KEY_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9-]*)")


_SAFE_SINGLE: dict[tuple[str, bool], set[str]] = {
    ("core", False): _SAFE_CORE_KEYS,
    ("user", False): {"name", "email", "useconfigonly"},
    ("init", False): {"defaultbranch"},
    ("fetch", False): {"prune"},
    ("push", False): {"default", "followtags"},
    ("index", False): {"version"},
    ("log", False): {"date"},
    ("status", False): {"showuntrackedfiles"},
    ("color", False): {"ui"},
    ("http", False): {
        "proxy",
        "lowspeedlimit",
        "lowspeedtime",
        "sslverify",
        "sslcaInfo".lower(),
    },
}
_SAFE_SUBSECTION: dict[str, set[str]] = {
    "branch": {"remote", "merge", "description"},
    "remote": {
        "url",
        "fetch",
        "mirror",
        "tagopt",
        "prune",
        "promisor",
        "partialclonefilter",
    },
}


def _config_key_allowed(section: str, subsection: str | None, key: str) -> bool:
    """Whether one config key is safe to run git against.

    Allowlist, not denylist: filter/diff/merge drivers, fsmonitor,
    hooks, credential helpers, includes, submodule and alias settings
    all execute programs, and an unknown key is doubt. Anything not
    listed here keeps the copy, however harmless it looks.
    """
    section = section.lower()
    key = key.lower()
    if section == "gc" and subsection is None:
        return True
    if section == "advice":
        return True
    if section in {"diff", "merge"} and subsection is None:
        return key not in {"tool", "driver", "textconv"}
    if subsection is None:
        allowed = _SAFE_SINGLE.get((section, False))
    else:
        allowed = _SAFE_SUBSECTION.get(section)
    return allowed is not None and key in allowed


def _audit_config_file(path: Path) -> str | None:
    if path.is_symlink():
        return f"git config {path} is a symlink, so it is unproven"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return f"git config {path} could not be read, so it is unproven"
    section: str | None = None
    subsection: str | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        header = _SECTION_RE.match(raw)
        if header is not None:
            name, quoted = header.group(1), header.group(2)
            if quoted is not None:
                section = name
                subsection = quoted.replace(chr(92) + '"', '"').replace(
                    chr(92) + chr(92), chr(92)
                )
            elif "-" in name:
                section, subsection = name.split("-", 1)
            else:
                section, subsection = name, None
            continue
        key_match = _KEY_RE.match(raw)
        if (
            key_match is None
            or section is None
            or (key_match.end() < len(raw) and raw[key_match.end()] not in " \t=")
        ):
            return f"git config {path} has an unparseable line, so it is unproven"
        if not _config_key_allowed(section, subsection, key_match.group(1)):
            return f"git config {path} sets {section}.{subsection or ''}.{key_match.group(1)}, outside the safe allowlist, so it is unproven"
    return None


def _commondir(gitdir: Path) -> Path | None:
    commondir = gitdir / "commondir"
    if not commondir.is_file() or commondir.is_symlink():
        return None
    try:
        target = commondir.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, UnicodeDecodeError, IndexError):
        return None
    common = Path(target)
    return common if common.is_absolute() else gitdir / common


def _gitdir_and_common(path: Path) -> tuple[Path, Path] | None:
    if _is_bare_candidate(path):
        return path, path
    entry = path / ".git"
    if entry.is_symlink():
        return None
    if entry.is_dir():
        return entry, entry
    if entry.is_file():
        try:
            first = entry.read_text(encoding="utf-8").splitlines()[0]
        except (OSError, UnicodeDecodeError, IndexError):
            return None
        if not first.startswith("gitdir:"):
            return None
        gitdir = Path(first[len("gitdir:") :].strip())
        if not gitdir.is_absolute():
            gitdir = path / gitdir
        if (gitdir / "commondir").exists():
            common = _commondir(gitdir)
            if common is None:
                return None
            return gitdir, common
        return gitdir, gitdir
    return None


def _config_audit(path: Path) -> str | None:
    resolved = _gitdir_and_common(path)
    if resolved is None:
        return "could not locate the checkout's git directory, so it is unproven"
    gitdir, common = resolved
    if gitdir.is_symlink() or common.is_symlink():
        return "the checkout's git directory is a symlink, so it is unproven"
    main_config = common / "config"
    if not main_config.is_file():
        return "the checkout has no readable git config, so it is unproven"
    candidates: list[Path] = [main_config]
    if gitdir / "config" != main_config:
        candidates.append(gitdir / "config")
    for extra in (gitdir / "config.worktree", common / "config.worktree"):
        if extra.is_file() or extra.is_symlink():
            candidates.append(extra)
    for candidate in dict.fromkeys(candidates):
        reason = _audit_config_file(candidate)
        if reason:
            return reason
    return None


def _submodule_reason(path: Path) -> str | None:
    resolved = _gitdir_and_common(path)
    if resolved is None:
        return "could not locate the checkout's git directory, so it is unproven"
    gitdir, common = resolved
    if (gitdir / "modules").exists() or (common / "modules").exists():
        return "checkout has submodule repositories under .git/modules"
    if (path / ".gitmodules").is_file():
        return "checkout declares submodules in .gitmodules"
    return None


def _is_bare_candidate(path: Path) -> bool:
    """Filesystem shape of a bare repo: HEAD, objects/ and refs/.

    A bare repo has no ``.git`` entry, so ``.git``-only detection misses
    it. This is only a candidate check; ``_check_checkout`` confirms it
    with git itself before trusting it.
    """
    try:
        return (
            (path / "HEAD").is_file()
            and (path / "objects").is_dir()
            and (path / "refs").is_dir()
        )
    except OSError:
        return False
