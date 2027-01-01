"""Preview one merged sandbox pull request locally, without running its code."""

import re
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from control_plane.sandbox import handoff, sync_join
from control_plane.sandbox.handoff import git, oid


@dataclass(frozen=True)
class Source:
    """Operator claims, not evidence of review or permission to publish."""

    number: int
    merge: str
    head: str
    title: str
    issue: int
    description: str = ""


@dataclass(frozen=True)
class Target:
    checkout: Path
    base: str
    # Keep reviews small. Count the whole git diff --binary patch.
    # Larger patches leave no preview directory. Before changing the cap,
    # test that the exact limit passes and one byte over holds the preview.
    max_bytes: int = 85_000


@dataclass
class History:
    source: Source
    base: str
    imported: str = ""
    main: str = ""
    parent: str = ""


@dataclass
class Preview:
    history: History
    paths: tuple[str, ...] = ()
    patch_bytes: int = 0
    title: str = ""
    body: str = ""
    commit: str = ""
    hold: str = ""


def first_parent(snapshot: Path, history: History) -> str:
    source = history.source
    merge = oid(source.merge)
    history.imported = oid(git(snapshot, "rev-parse", handoff.BASE_REF))
    history.main = oid(git(snapshot, "rev-parse", handoff.RESULT_REF))
    chain = git(snapshot, "rev-list", "--first-parent", history.main).splitlines()
    if (
        history.imported not in chain
        or merge not in chain[: chain.index(history.imported)]
    ):
        raise ValueError("Not a main merge after the import.")
    parents = git(snapshot, "show", "-s", "--format=%P", merge).split()
    if len(parents) != 2 or parents[1] != oid(source.head):
        raise ValueError("Expected two parents with the supplied head second.")
    subject = git(snapshot, "show", "-s", "--format=%s", merge)
    match = re.fullmatch(
        rf"Merge pull request '.+' \(#{source.number}\) from (\S+) into main", subject
    )
    if not match or source.number < 1:
        raise ValueError("Cannot match the Forgejo pull request to main.")
    if (
        "campo-sync/" in match[1]
        or git(snapshot, "show", "-s", "--format=%ae", source.head)
        == "sync@campo.invalid"
    ):
        raise ValueError("Cannot preview a repository sync.")
    if not handoff.git_ancestor(snapshot, history.imported, source.head):
        raise ValueError("Head does not descend from the import.")
    return oid(parents[0])


def changes(snapshot: Path, report: Preview, limit: int) -> str:
    # Disable rename detection so both paths and their modes are always visible.
    args = (
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        report.history.parent,
        report.history.source.merge,
    )
    rows = git(snapshot, *args, "--raw", "-z", raw=True).split("\0")[:-1]
    if not rows:
        raise ValueError("Empty change.")
    report.paths = tuple(rows[1::2])
    patch = git(snapshot, *args, "--binary", "--full-index", raw=True)
    report.patch_bytes = len(patch.encode("utf-8", "surrogateescape"))
    if report.patch_bytes > limit:
        raise ValueError("Patch exceeds the byte limit.")
    for row in rows[::2]:
        modes = row[1:].split()[:2]
        if not set(modes) <= {"000000", "100644", "100755"}:
            raise ValueError("Only regular files are supported.")
    return patch


def draft(repo: Path, report: Preview) -> None:
    source = report.history.source
    title = re.sub(
        r"^(?:\[CAM-\d+\]|CAM-\d+)\s*[:\-]?\s*", "", source.title.strip(), flags=re.I
    )
    # Strip one leading sandbox ticket prefix, then block leftover internal IDs,
    # release-train tags, brackets, `#` issue links, and `@` mentions. Relaxing
    # these could leak private tracker references or trigger unintended GitHub
    # auto-links and notifications; retest test_wrong_head_unrelated_merge_and_non_merge
    # if any pattern changes.
    if (
        source.issue < 1
        or not title.isprintable()
        or not re.search("[a-zA-Z]", title)
        or re.search(r"CAM-\d+|release[ -]train|[\[\]#@]", title, re.I)
    ):
        raise ValueError("Supply a plain English title and a GitHub issue number.")
    # Only an unambiguous declaration counts. Never quote the private description.
    complete = re.fullmatch(
        rf"(?:closes|fixes|resolves) #{source.issue}\.?",
        source.description.strip(),
        re.I,
    )
    reference = ("Closes" if complete else "Part of") + f" #{source.issue}"
    template = git(
        repo,
        "show",
        f"{report.history.base}:.github/pull_request_template.md",
        raw=True,
    )
    marker = "<!-- Describe the change in plain English. -->"
    if template.count(marker) != 1:
        raise ValueError("Unsupported upstream pull request template.")
    # Answer only the questions we can answer at preview time.
    for label, answer in {
        "Existing tools": "The operator still needs to list the tools considered.",
        "Manual steps": "The operator still needs to confirm any setup steps.",
        "Checks": "Local patch check only. No project tests ran in this preview.",
    }.items():
        template, count = re.subn(
            rf"(?m)^- \*\*{label}:\*\* .*?(?:\n  [^\n]*)*$",
            f"- **{label}:** {answer}",
            template,
        )
        if count != 1:
            raise ValueError("Unsupported upstream pull request template.")
    report.title = title
    report.body = template.replace(marker, f"{title}\n\n{reference}")


def replay(repo: Path, report: Preview, patch: str) -> str:
    git(repo, "read-tree", report.history.base)
    try:
        git(repo, "apply", "--cached", "--check", "--whitespace=nowarn", message=patch)
        git(repo, "apply", "--cached", "--whitespace=nowarn", message=patch)
    except RuntimeError as error:
        raise ValueError(
            "Patch conflicts, lacks a prerequisite or is already upstream."
        ) from error
    tree = oid(git(repo, "write-tree"))
    if tree == sync_join.tree(repo, report.history.base):
        raise ValueError("No change to the upstream tree.")
    commit = oid(
        git(
            repo,
            "-c",
            "user.name=Local preview",
            "-c",
            "user.email=preview@campo.invalid",
            "commit-tree",
            tree,
            "-p",
            report.history.base,
            "-m",
            report.title,
        )
    )
    git(repo, "update-ref", "refs/heads/preview", commit)
    return commit


def preview(
    snapshot: Path,
    source: Source,
    target: Target,
    destination: Path,
) -> Preview:
    """Leave a private bare repository only on success. Never touch either input index."""
    upstream, base = target.checkout, target.base
    report = Preview(History(source, base))
    try:
        report.history.parent = first_parent(snapshot, report.history)
        patch = changes(snapshot, report, target.max_bytes)
        if git(upstream, "rev-parse", "HEAD") != oid(base):
            raise ValueError("Upstream HEAD differs from the pinned base.")
        if git(upstream, "rev-parse", "--is-shallow-repository") != "false" or git(
            upstream, "config", "--get-regexp", r"^remote\..*\.promisor$", accept=(0, 1)
        ):
            raise ValueError("Use a complete local upstream checkout.")
        if destination.exists() or destination.is_symlink():
            raise ValueError("Choose a new private destination.")
        # Refuse destinations inside or enclosing either input repository so the
        # temporary directory and final rename never modify snapshot or upstream.
        dest_parent = destination.parent.resolve()
        dest_resolved = dest_parent / destination.name
        for inp in (snapshot.resolve(), upstream.resolve()):
            if (
                dest_resolved.is_relative_to(inp)
                or dest_parent.is_relative_to(inp)
                or inp.is_relative_to(dest_resolved)
            ):
                raise ValueError("Destination must be outside snapshot and upstream.")
        with TemporaryDirectory(dir=destination.parent) as temp:
            repo = Path(temp) / "preview.git"
            # Wider access could expose the operator's source description and
            # unreviewed commit to other local users. If the mode changes,
            # update the 0o700 assertion in tests/test_sandbox_publish_plan.py.
            repo.mkdir(mode=0o700)
            bundle = Path(temp).resolve() / "base.bundle"
            if handoff.seed(upstream, base, bundle) != base:
                raise ValueError("Unexpected upstream commit.")
            git(repo, "init", "--bare", "--initial-branch=preview")
            git(repo, "fetch", "--no-tags", "--", str(bundle), handoff.BASE_REF)
            draft(repo, report)
            commit = replay(repo, report, patch)
            repo.rename(destination)
            report.commit = commit
    except (ValueError, OSError) as error:
        report.hold = str(error)
    except RuntimeError:
        report.hold = (
            "Git could not read the inputs, load the template or prepare the preview."
        )
    return report
