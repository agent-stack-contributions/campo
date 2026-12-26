"""Audit of a scratch checkout's git config before any git runs on it.

A copy's config may define filters, fsmonitor, hooks or includes
that execute programs, and those programs can read a token from a
parent process's /proc environ even with a clean git environment.
So config is allowlisted before any git command runs on it.

Parsing is done by git itself, not by hand: `git config --file
<path> --no-includes --list -z` from a fresh directory outside
the copy. Hand-parsing (splitlines() also splits on U+2028/form
feed; git splits only on newline) disagreed with git and hid a
`clean` driver. Listing one named file runs no filters/hooks.
"""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def _run_git(
    git: str,
    env: dict[str, str],
    target: list[str],
    args: tuple[str, ...],
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str] | None:
    """One git invocation with `target` (--git-dir/--work-tree) set.
    `cwd` is the audited checkout, so work-tree commands (ls-files,
    status) see the whole checkout, not just a subdirectory of the
    caller's working directory.
    """
    try:
        return subprocess.run(  # noqa: S603 -- fixed git command on a local path
            [
                git,
                "--no-optional-locks",
                "--no-pager",
                "-c",
                # core.ignorecase=true hides untracked A.txt beside tracked
                # a.txt from status; force case-sensitive listing so it is seen.
                "core.ignorecase=false",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.pager=cat",
                "-c",
                "core.attributesFile=/dev/null",
                "-c",
                "protocol.ext.allow=never",
                "-c",
                "credential.helper=",
                *target,
                *args,
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=cwd,
            # 10s: see _git docstring; on expiry the copy is kept.
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return None


def _git(path: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    """Run one fixed git command, None when it cannot run at all.
    Run _config_audit first: overrides, a token-free env and the 10s
    timeout do not stop copy-controlled programs; expiry keeps the copy.
    Before raising it, time worst-case local git calls (status,
    for-each-ref) on a large checkout; before lowering it, verify
    slow-disk timings still finish, since expiry only keeps the copy.

    The audited git directory is passed explicitly (--git-dir, and
    --work-tree for non-bare checkouts) instead of letting git discover
    the repository from `path`. Discovery falls back when the audited
    .git is invalid (e.g. a dangling HEAD) and can also walk up to a
    parent directory, in which case git would read a different config
    than the one audited and could run copy-controlled programs.
    When the audited layout cannot be located, return None so the
    caller keeps the copy. Bare-ness is probed with --git-dir alone:
    passing --work-tree would mask core.bare=true. Every call runs
    with cwd set to the audited checkout: without it, git would run
    in the caller's directory and work-tree listings would be
    limited to a subdirectory of the copy.
    """
    git = shutil.which("git")
    if git is None:
        return None
    resolved = _gitdir_and_common(path)
    if resolved is None:
        return None
    gitdir, _common = resolved
    if gitdir.is_symlink():
        return None
    env = {
        "PATH": os.environ.get("PATH", ""),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }
    probe = _run_git(
        git,
        env,
        ["--git-dir", str(gitdir)],
        ("rev-parse", "--is-bare-repository"),
        cwd=path,
    )
    if probe is None or probe.returncode != 0:
        return None
    target = ["--git-dir", str(gitdir)]
    if probe.stdout.strip() == "false":
        target += ["--work-tree", str(path)]
    elif probe.stdout.strip() != "true":
        return None
    return _run_git(git, env, target, args, cwd=path)


def _git_lines(output: str) -> list[str]:
    """Split git output on newline only.

    ``str.splitlines()`` also splits on U+2028, form feed and other
    Unicode line boundaries that git allows inside ref/file names, so
    a record could be split and slip past a check. Drop only the
    single empty tail left by a final newline; interior empties stay
    so callers treat them as unparseable.
    """
    parts = output.split("\n")
    if parts and parts[-1] == "":
        parts.pop()
    return parts


def _parse_published_shas(output: str) -> list[str] | str:
    """Parse ``for-each-ref %(objectname)`` output, or a keep reason."""
    published: list[str] = []
    for line in _git_lines(output):
        if len(line) not in (40, 64) or not all(
            char in "0123456789abcdef" for char in line
        ):
            return "git for-each-ref returned an unparseable sha, so it is unproven"
        published.append(line)
    return published


def _parse_ref_records(output: str) -> list[tuple[str, str]] | str:
    """Parse NUL-separated ``%(refname)%00%(objecttype)`` records.

    A record that does not split into exactly a refname and an
    objecttype is a keep reason, never a skipped record: skipping
    hid branches whose names contain Unicode whitespace.
    """
    records: list[tuple[str, str]] = []
    for line in _git_lines(output):
        parts = line.split("\x00")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            return (
                "git for-each-ref returned an unparseable ref record, so it is unproven"
            )
        records.append((parts[0], parts[1]))
    return records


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
    as unproven and keeps the copy. Before raising it, time
    ``git config --list`` on the largest config seen; before
    lowering it, verify large/malformed configs still parse.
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


def _gitdir_and_common(path: Path) -> tuple[Path, Path] | None:
    """(gitdir, common dir) for a checkout, or None when unproven.

    Any commondir keeps the copy: with one, git reads config from
    the common directory while a .git-only audit would miss it.
    Auditing a commondir's target correctly is not worth the risk,
    so every commondir (bare, .git directory, or .git file) fails.
    A ``.git`` file also keeps the copy: gitdir spelling (trailing
    spaces, relative forms) is not something an audit can safely
    reproduce, and linked worktrees and submodules use them too.
    A bare-shaped path that also has a ``.git`` entry keeps it too:
    git uses ``.git`` while a bare-first audit would use the path's
    own config, and the audit and git must never disagree.
    """
    entry = path / ".git"
    try:
        if entry.is_symlink() or entry.is_file():
            return None
    except OSError:
        return None
    if _is_bare_candidate(path):
        return None if entry.exists() or (path / "commondir").exists() else (path, path)
    if entry.is_dir():
        return None if (entry / "commondir").exists() else (entry, entry)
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


def _alternates_file_reason(path: Path, objects_dir: Path, target: Path) -> str | None:
    """Why one ``objects/info/alternates`` file keeps `target`, or None."""
    try:
        if path.is_symlink():
            return f"{path} is a symlink, so it is unproven"
        if not path.is_file():
            return None
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return f"could not read {path}, so it is unproven"
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            continue
        entry = Path(line)
        # Relative alternates entries resolve against the objects
        # directory holding this file (verified against git 2.47.3).
        base = entry if entry.is_absolute() else objects_dir / entry
        try:
            resolved = base.resolve()
        except OSError:
            return f"could not resolve alternates entry {line!r}, so it is unproven"
        if resolved == target or target in resolved.parents:
            return (
                "another repository under the scratch root borrows objects "
                f"from this copy via {path}, so removing it would corrupt it"
            )
    return None


def _alternates_borrower_reason(root: Path, candidate: Path) -> str | None:
    """Why a repo under `root` borrows objects from `candidate`, or None.

    ``git clone --shared``/``--reference`` record the source's ``objects``
    in the borrower's ``objects/info/alternates``; deleting the source
    breaks the borrower. Borrowers outside `root` cannot be found (PR body).
    """
    target, stack = candidate.resolve(), [root]
    while stack:
        try:
            entries = list(stack.pop().iterdir())
        except OSError:
            return "could not traverse the scratch root for alternates borrowers, so it is unproven"
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir():
                continue
            if entry.name == "objects":
                reason = _alternates_file_reason(
                    entry / "info" / "alternates", entry, target
                )
                if reason:
                    return reason
            stack.append(entry)
    return None
