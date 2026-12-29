"""Read-only git collection for merged-but-undeployed inventory.

Gathers merged commits and ancestry from a local git checkout. The
operator still supplies running/release refs; git alone cannot show
intent or approval state.
"""

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any


def _git(repo: Path, *args: str) -> str | None:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }
    git = shutil.which("git")
    if git is None:
        return None
    try:
        result = subprocess.run(  # noqa: S603 -- fixed git args on a local path
            [git, "-C", str(repo), "--no-pager", *args],
            capture_output=True,
            text=True,
            env=env,
            # Per git call, not a whole-run limit: one rev-list per
            # merge, plus per-target rev-parse/rev-list calls, so a
            # long history makes many calls. Local git calls take
            # milliseconds on this repo and the whole CLI under a
            # second; 30s is headroom for a slow or hung checkout,
            # not an expected duration. On expiry _git returns None
            # and callers report that data as unknown, never clean.
            # Before changing it, time the slowest single call on
            # the largest checkout; when raising, remember the
            # per-merge calls add up over a long history.
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return None
    return result.stdout if result.returncode == 0 else None


def _infer_effects(paths: list[str]) -> list[str]:
    effects = []
    for path in paths:
        lowered = path.lower()
        if "migration" in lowered and "migration" not in effects:
            effects.append("migration")
        if (
            lowered.startswith("config/")
            or "/config/" in lowered
            or lowered.endswith(("config.json", "config.yaml", "config.yml"))
        ) and "config" not in effects:
            effects.append("config")
        if (
            lowered.startswith("shared/") or "/shared/" in lowered
        ) and "shared" not in effects:
            effects.append("shared")
    return effects


def collect_commits(repo: Path, branch: str) -> list[dict[str, Any]] | None:  # noqa: C901, PLR0912 -- git parsing only
    """Merged (non-merge) commits on ``branch``.

    Merge commits themselves are not work -- they are attributed to the
    merger and would duplicate the branch author -- so they are excluded
    and the work is attributed to its own author. ``merged_at`` is the
    committer date of the first-parent merge that brought the commit onto
    the branch (its author date may be far older); direct commits fall
    back to their own committer date.
    """
    branch_sha = _resolve_commit(repo, branch)
    if not branch_sha:
        return None
    merges_out = _git(
        repo,
        "log",
        "--first-parent",
        "--merges",
        "--format=MERGE%x09%H%x09%P%x09%cd",
        "--date=iso-strict",
        "--end-of-options",
        branch_sha,
        "--",
    )
    if merges_out is None:
        return None
    merges: list[tuple[str, str, str]] = []
    for line in merges_out.splitlines():
        if not line.startswith("MERGE\t"):
            continue
        parts = line.split("\t")
        if len(parts) != 4:
            return None
        _, _sha, parents_str, cdate = parts
        parents = parents_str.split() if parents_str else []
        if len(parents) >= 2:
            merges.append((parents[0], parents[1], cdate))
    out = _git(
        repo,
        "log",
        "--no-merges",
        "--format=COMMIT%x09%H%x09%an%x09%cd",
        "--date=iso-strict",
        "--name-only",
        "--end-of-options",
        branch_sha,
        "--",
    )
    if out is None:
        return None
    commits: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in out.splitlines():
        if line.startswith("COMMIT\t"):
            _, sha, author, merged_at = line.split("\t", 3)
            current = {
                "sha": sha,
                "author": author,
                "merged_at": merged_at,
                "paths": [],
            }
            commits.append(current)
        elif line.strip() and current is not None:
            current["paths"].append(line.strip())
    merge_date: dict[str, str] = {}
    for first_parent, second_parent, cdate in merges:
        introduced = _git(
            repo,
            "rev-list",
            "--end-of-options",
            second_parent,
            f"^{first_parent}",
            "--",
        )
        if introduced is None:
            return None
        for sha in introduced.split():
            merge_date.setdefault(sha, cdate)
    for commit in commits:
        if commit["sha"] in merge_date:
            commit["merged_at"] = merge_date[commit["sha"]]
    for commit in commits:
        commit["effects"] = _infer_effects(commit["paths"])
    return commits


def _resolve_commit(repo: Path, ref: str) -> str:
    """Resolve ``ref`` to a commit SHA without allowing leading-dash git flags."""
    if not ref or ref.startswith("-"):
        return ""
    sha = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    return sha.strip() if sha is not None else ""


def _extra_vs_branch(repo: Path, sha: str, branch: str) -> list[str] | None:
    """Commits in ``sha`` that are not on ``branch`` (unreviewed), or None
    when ancestry cannot be determined."""
    if not sha or not branch:
        return []
    if sha.startswith("-"):
        return None
    branch_sha = _resolve_commit(repo, branch)
    if not branch_sha:
        return None
    out = _git(repo, "rev-list", "--end-of-options", sha, f"^{branch_sha}", "--")
    if out is None:
        return None
    return out.split()


def _resolve_and_ancestors(repo: Path, ref: str) -> tuple[str, list[str] | None]:
    sha = _resolve_commit(repo, ref)
    if not sha:
        return "", None
    ancestors = _git(repo, "rev-list", "--end-of-options", sha, "--")
    return sha, ancestors.split() if ancestors is not None else None


def _parse_name_value(items: list[str]) -> dict[str, str]:
    parsed = {}
    for item in items:
        if "=" in item:
            name, value = item.split("=", 1)
            parsed[name] = value
        else:
            parsed[item] = ""
    return parsed


def _build_cli_target(  # noqa: C901, PLR0912, PLR0913, PLR0915 -- one field per CLI source
    repo: Path,
    name: str,
    overlay: dict[str, Any],
    target_ref: str,
    release_ref: str,
    branch: str,
    warnings: list[str],
) -> dict[str, Any]:
    entry = {"name": name, **overlay}
    entry["name"] = name
    running_input = target_ref or str(
        overlay.get("running_sha") or overlay.get("running_ref") or ""
    )
    if target_ref:
        # CLI --target overrides any stale running ref or cached ancestry from targets-json.
        for key in (
            "running_ref",
            "running_sha",
            "deployed_shas",
            "ancestors",
            "running_extra_shas",
        ):
            entry.pop(key, None)
    if running_input:
        sha, ancestors = _resolve_and_ancestors(repo, running_input)
        if sha:
            for key in ("running_ref", "ancestors", "deployed_shas"):
                entry.pop(key, None)
            entry["running_sha"] = sha
            entry["provenance"] = (
                overlay.get("provenance") if not target_ref else "known"
            ) or "known"
            if ancestors is not None:
                entry["deployed_shas"] = ancestors
            extra = _extra_vs_branch(repo, sha, branch)
            if extra is None:
                entry["extra_unknown"] = True
                warnings.append(
                    f"could not determine commits of {name} running ref "
                    f"{running_input!r} that are absent from {branch!r}"
                )
            else:
                entry["running_extra_shas"] = extra
        else:
            if target_ref:
                entry["running_sha"] = ""
                entry["provenance"] = "unknown"
                entry.pop("deployed_shas", None)
                entry.pop("ancestors", None)
                warnings.append(
                    f"running ref {target_ref!r} for {name} could not be resolved"
                )
            else:
                entry["extra_unknown"] = True
    else:
        entry.setdefault("running_sha", "")
        entry.setdefault("provenance", "unknown")
    release_input = release_ref or str(
        overlay.get("release_sha") or overlay.get("release_ref") or ""
    )
    if release_ref:
        # CLI --release overrides any stale release ref or cached ancestry from targets-json.
        for key in (
            "release_ref",
            "release_sha",
            "release_deployed_shas",
            "release_ancestors",
            "release_extra_shas",
        ):
            entry.pop(key, None)
    if release_input:
        sha, ancestors = _resolve_and_ancestors(repo, release_input)
        if sha:
            for key in ("release_ref", "release_ancestors", "release_deployed_shas"):
                entry.pop(key, None)
            entry["release_sha"] = sha
            if ancestors is not None:
                entry["release_deployed_shas"] = ancestors
            else:
                warnings.append(
                    f"release {release_input!r} for {name} has unknown ancestry"
                )
            extra = _extra_vs_branch(repo, sha, branch)
            if extra is None:
                entry["extra_unknown"] = True
                warnings.append(
                    f"could not determine commits of release {release_input!r} "
                    f"for {name} that are absent from {branch!r}"
                )
            else:
                entry["release_extra_shas"] = extra
        else:
            if release_ref:
                entry["release_sha"] = ""
                entry.pop("release_deployed_shas", None)
                entry.pop("release_ancestors", None)
                warnings.append(
                    f"release {release_ref!r} for {name} could not be resolved; "
                    "release state unknown"
                )
            else:
                entry["extra_unknown"] = True
    return entry
