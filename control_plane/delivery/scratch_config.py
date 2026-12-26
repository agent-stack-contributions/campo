"""Audit of a scratch checkout's git config before any git runs on it.

A copy's config may define filters, fsmonitor, hooks or includes
that execute programs, and those programs can read a token from a
parent process's /proc environ even when git itself is given a
clean environment. So config is allowlisted before any git
command runs on the checkout.

Parsing is done by git itself, not by hand: `git config --file
<path> --no-includes --list -z` run from a fresh directory
outside the copy. Hand-parsing (for example splitlines(), which
also splits on U+2028 and form feed while git splits only on
newline) disagreed with git and let a `clean` driver hide under
a fake section. Listing one named file with --no-includes runs
no filters, hooks or includes and reads no other config file.
"""

import os
import shutil
import subprocess
import tempfile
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
        "sslcainfo",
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
    # gc.*, advice.* and top-level diff/merge keys (diff.external, merge.tool,
    # ...) name or may name programs, and no git command here needs them.
    # Deny all three rather than allowlisting harmless-looking values.
    if section in {"gc", "advice", "diff", "merge"} and subsection is None:
        return False
    if subsection is None:
        allowed = _SAFE_SINGLE.get((section, False))
    else:
        allowed = _SAFE_SUBSECTION.get(section)
    return allowed is not None and key in allowed


def _git_config_entries(path: Path) -> list[str] | str:
    """Keys in one config file, via git's own parser, or a keep reason.

    Runs outside the copy in a fresh temporary directory with a
    token-free environment and --no-includes, so listing the file
    cannot execute copy-controlled programs or read other files.

    timeout=10 bounds one parser call on an untrusted file: a local
    ``git config --list`` finishes in well under a second, and a
    hang past 10s raises TimeoutExpired, which the caller treats
    as unproven and keeps the copy.
    """
    git = shutil.which("git")
    if git is None:
        return "git is not installed, so git config is unproven"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }
    try:
        with tempfile.TemporaryDirectory() as neutral:
            done = subprocess.run(  # noqa: S603 -- fixed git command, named --file
                [
                    git,
                    "--no-optional-locks",
                    "--no-pager",
                    "config",
                    "--file",
                    str(path),
                    "--no-includes",
                    "--list",
                    "-z",
                ],
                capture_output=True,
                env=env,
                cwd=neutral,
                # 10s: see docstring; on expiry the copy is kept.
                timeout=10,
                check=False,
            )
    except (OSError, subprocess.SubprocessError):
        return f"git config {path} could not be listed, so it is unproven"
    if done.returncode != 0:
        return f"git config {path} could not be parsed, so it is unproven"
    try:
        entries = done.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return f"git config {path} is not valid UTF-8, so it is unproven"
    keys: list[str] = []
    for raw in entries.split("\x00"):
        if raw:
            keys.append(raw.split("\n", 1)[0])
    return keys


def _audit_config_file(path: Path) -> str | None:
    if path.is_symlink():
        return f"git config {path} is a symlink, so it is unproven"
    if not path.is_file():
        return f"git config {path} is not a readable file, so it is unproven"
    listed = _git_config_entries(path)
    if isinstance(listed, str):
        return listed
    for full_key in listed:
        parts = full_key.split(".")
        if len(parts) < 2:
            return f"git config {path} has an unparseable key {full_key!r}"
        section, key = parts[0], parts[-1]
        subsection = ".".join(parts[1:-1]) or None
        if not _config_key_allowed(section, subsection, key):
            return f"git config {path} sets {full_key}, outside the safe allowlist, so it is unproven"
    return None


def _gitdir_from_file(entry: Path, path: Path) -> Path | None:
    """Gitdir named by a ``.git`` file, or None when unproven."""
    try:
        first = entry.read_text(encoding="utf-8").split("\n")[0]
    except (OSError, UnicodeDecodeError, IndexError):
        return None
    if not first.startswith("gitdir:"):
        return None
    gitdir = Path(first[len("gitdir:") :].strip())
    if not gitdir.is_absolute():
        gitdir = path / gitdir
    if (gitdir / "commondir").exists():
        return None
    return gitdir


def _gitdir_and_common(path: Path) -> tuple[Path, Path] | None:
    """(gitdir, common dir) for a checkout, or None when unproven.

    Any commondir keeps the copy: with one, git reads config from
    the common directory while a .git-only audit would miss it.
    Auditing a commondir's target correctly is not worth the risk,
    so every commondir (bare, .git directory, or .git file) fails.
    """
    if _is_bare_candidate(path):
        return None if (path / "commondir").exists() else (path, path)
    entry = path / ".git"
    if entry.is_symlink():
        return None
    if entry.is_dir():
        return None if (entry / "commondir").exists() else (entry, entry)
    if entry.is_file():
        gitdir = _gitdir_from_file(entry, path)
        return None if gitdir is None else (gitdir, gitdir)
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


def _is_checkout_root(entry: Path) -> bool:
    """Whether `entry` itself is a checkout (has .git, or is bare)."""
    try:
        if _is_bare_candidate(entry):
            return True
        return entry.joinpath(".git").exists() or entry.joinpath(".git").is_symlink()
    except OSError:
        return False


def _loose_reason(path: Path, checkouts: list[Path]) -> str | None:
    """Why work outside every proven checkout keeps the copy, or None.

    Only files inside a checkout are proven by git. A loose file or
    symlink beside a checkout (pr-1/notes.patch next to pr-1/repo) is
    the only copy of its kind and must not be deleted with the copy.
    Directories inside a checkout are not descended into; their
    contents are proven by git, not by this walk.
    """
    if _is_checkout_root(path):
        return None
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            entries = list(current.iterdir())
        except OSError:
            return "could not traverse the copy to find loose work, so it is unproven"
        for entry in entries:
            try:
                if entry.name == ".git":
                    continue
                if entry.is_symlink():
                    return (
                        f"{entry.name} lies outside every git checkout, "
                        "so its contents are unproven"
                    )
                if _is_checkout_root(entry):
                    continue
                if not entry.is_dir():
                    return (
                        f"{entry.name} lies outside every git checkout, "
                        "so its contents are unproven"
                    )
                stack.append(entry)
            except OSError:
                return (
                    "could not traverse the copy to find loose work, so it is unproven"
                )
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
