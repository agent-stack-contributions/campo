"""Transfer selected Git revisions between the host and a sandbox."""

import argparse
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from control_plane.sandbox.cli import Sandbox

BASE_REF = "refs/heads/main"
RESULT_REF = "refs/heads/candidate"
SUBMISSION_REF = "refs/heads/submission"
GIT_TIMEOUT_MINUTES = 15


def name(value: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", value):
        raise ValueError("Repository names use lowercase letters, digits and hyphens.")
    return value


def oid(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("Expected a SHA-1 Git object ID.")
    return value


class GitError(RuntimeError):
    def __init__(self, message: str, returncode: int):
        super().__init__(message)
        self.returncode = returncode


def git(
    directory: Path,
    *args: str,
    headers: str = "",
    message: str | None = None,
    raw: bool = False,
    accept: tuple[int, ...] = (0,),
) -> str:
    # Don't read user Git settings, invoke checkout filters, or use a credential helper.
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(Path.home()),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    if headers:
        env.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="http.extraHeader",
            GIT_CONFIG_VALUE_0=headers,
        )
    executable = shutil.which("git")
    if not executable:
        raise RuntimeError("Git is required for repository handoff.")
    try:
        result = subprocess.run(  # noqa: S603 -- Git, fixed argument arrays, no shell
            [
                executable,
                "-C",
                str(directory),
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "http.followRedirects=false",
                "-c",
                "transfer.fsckObjects=true",
                *args,
            ],
            capture_output=True,
            input=message.encode("utf-8", "surrogateescape")
            if message is not None
            else None,
            env=env,
            timeout=GIT_TIMEOUT_MINUTES * 60,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(
            f"Git {args[0]} timed out after {GIT_TIMEOUT_MINUTES} minutes. "
            "Check the repository size, available disk space and connection."
        ) from error
    if result.returncode not in accept:
        raise GitError(
            f"Git {args[0]} failed: {result.stderr.decode(errors='replace').strip()}",
            result.returncode,
        )
    stdout = result.stdout.decode("utf-8", "surrogateescape")
    return stdout if raw else stdout.strip()


def git_ancestor(repository: Path, base: str, head: str) -> bool:
    """Whether `head` contains `base`. A commit the repository lacks is no ancestor."""
    if (
        git(repository, "cat-file", "--batch-check", message=base + "\n")
        == f"{base} missing"
    ):
        return False
    return base in git(repository, "merge-base", "--all", base, head).splitlines()


def seed(source: Path, revision: str, output: Path) -> str:
    commit = oid(
        git(source, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}")
    )
    with TemporaryDirectory() as temp:
        repo = Path(temp)
        git(repo, "init", "--bare", "--initial-branch=main")
        git(
            repo,
            "fetch",
            "--no-tags",
            "--",
            str(source.resolve()),
            f"{commit}:{BASE_REF}",
        )
        git(repo, "bundle", "create", str(output), BASE_REF)
    return commit


def validate_bundle(bundle: Path, base: str, head: str, destination: Path) -> str:
    """Import a candidate branch into an empty bare repository, without a checkout."""
    if bundle.is_symlink() or not bundle.is_file():
        raise ValueError("Expected a regular Git bundle.")
    git(destination, "init", "--bare", "--initial-branch=candidate")
    git(destination, "bundle", "verify", str(bundle))
    refs = git(destination, "bundle", "list-heads", str(bundle)).splitlines()
    if sorted(refs) != sorted([f"{oid(base)} {BASE_REF}", f"{oid(head)} {RESULT_REF}"]):
        raise ValueError("Bundle refs do not match the recorded revisions.")
    git(
        destination,
        "fetch",
        "--no-tags",
        "--",
        str(bundle),
        f"{BASE_REF}:{BASE_REF}",
        f"{RESULT_REF}:{RESULT_REF}",
    )
    git(destination, "merge-base", "--is-ancestor", base, head)
    return oid(git(destination, "rev-parse", f"{head}^{{tree}}"))


def write_submission(
    repository: Path, base: str, head: str, tree: str, author: tuple[str, str]
) -> str:
    revisions = git(
        repository,
        "rev-list",
        "--reverse",
        "--topo-order",
        "--parents",
        f"{base}..{head}",
    )
    rewritten: dict[str, str] = {}
    for revision in revisions.splitlines():
        commit, *parents = revision.split()
        parent_arguments: list[str] = []
        for parent in parents:
            parent_arguments.extend(("-p", rewritten.get(parent, parent)))
        rewritten[commit] = git(
            repository,
            "-c",
            f"user.name={author[0]}",
            "-c",
            f"user.email={author[1]}",
            "commit-tree",
            git(repository, "rev-parse", f"{commit}^{{tree}}"),
            *parent_arguments,
            "-F",
            "-",
            message=git(
                repository, "show", "-s", "--format=format:%B", commit, raw=True
            ),
        )
    submission = rewritten.get(head, head)
    if git(repository, "rev-parse", f"{submission}^{{tree}}") != tree:
        raise ValueError("The submission tree does not match the handoff.")
    git(repository, "update-ref", SUBMISSION_REF, submission)
    return submission


def collect(
    handoff: Path, destination: Path, author: tuple[str, str] | None = None
) -> None:
    if destination.exists() or destination.is_symlink():
        raise ValueError("Choose a new directory for the collected repositories.")
    manifest = json.loads((handoff / "repos.json").read_text())
    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        raise ValueError("Unrecognized handoff format.")
    info = manifest.get("repositories")
    if not isinstance(info, dict) or not info:
        raise ValueError("The handoff contains no repositories.")
    with TemporaryDirectory(dir=destination.parent) as temp:
        stage = Path(temp) / "review"
        stage.mkdir()
        summaries = []
        for key, record in info.items():
            alias = name(key)
            if not isinstance(record, dict) or not all(
                isinstance(record.get(field), str)
                for field in ("branch", "base", "head", "tree")
            ):
                raise ValueError(f"Invalid handoff entry for {alias}.")
            target = stage / (alias + ".git")
            target.mkdir()
            tree = validate_bundle(
                handoff / (alias + ".bundle"), record["base"], record["head"], target
            )
            if tree != record["tree"]:
                raise ValueError(
                    f"The imported tree for {alias} does not match the handoff."
                )
            heading = f"{alias}  {record['base'][:12]}..{record['head'][:12]}"
            if author is not None:
                submission = write_submission(
                    target, record["base"], record["head"], tree, author
                )
                heading += f"  (submission {submission[:12]})"
            summaries.append(
                (
                    heading,
                    git(
                        target, "diff", "--no-ext-diff", "--stat", BASE_REF, RESULT_REF
                    ),
                )
            )
        stage.rename(destination)
    for heading, summary in summaries:
        print(heading)
        print(summary)


def atomic_json(path: Path, record: dict[str, Any]) -> None:
    pending = path.with_suffix(".new")
    pending.write_text(json.dumps(record, indent=2) + "\n")
    pending.replace(path)


def add(
    lab: "Sandbox",
    alias: str,
    source: Path,
    revision: str,
    access_config: Path | None = None,
) -> None:
    name(alias)
    record = lab.repository_state / (alias + ".json")
    print(f"Preparing a Git bundle for {alias}...", flush=True)
    with TemporaryDirectory() as temp:
        bundle = Path(temp) / "source.bundle"
        commit = seed(source, revision, bundle)
        if record.exists():
            binding = json.loads(record.read_text())
            if binding["base"] != commit:
                raise ValueError(
                    "Use a different name to import another base revision."
                )
        else:
            binding = {"base": commit, "operation": uuid4().hex, "ready": False}
            record.parent.mkdir(mode=0o700, exist_ok=True)
            atomic_json(record, binding)
        extra: tuple[str, ...] = ()
        if access_config is not None:
            from control_plane.sandbox import forge_access_config, settings

            settings_file = settings.read_yaml(access_config)
            if not isinstance(settings_file, dict):
                raise ValueError("The settings file must contain a mapping.")
            access = forge_access_config.parse(settings_file.get("git_host", {})).get(
                "access"
            )
            if access is None:
                raise ValueError("The settings file must contain git_host.access.")
            extra = (json.dumps(access),)
        lab.repo("add", alias, commit, binding["operation"], *extra, upload=bundle)
        atomic_json(record, {**binding, "ready": True})
    print(f"Imported {alias} at {commit} into sandbox Forgejo.")


def sync(lab: "Sandbox", alias: str, source: Path, revision: str) -> None:
    record = lab.repository_state / (name(alias) + ".json")
    if not record.is_file():
        raise ValueError(f"Import {alias} before syncing it.")
    binding = json.loads(record.read_text())
    if not binding["ready"]:
        raise ValueError(f"Finish importing {alias} before syncing it.")
    with TemporaryDirectory() as temp:
        bundle = Path(temp) / "source.bundle"
        head = seed(source, revision, bundle)
        commits = [head]
        pending = binding.get("pending")
        if pending and pending != head:
            commits.append(oid(pending))
        result = json.loads(
            lab.repo(
                "sync",
                alias,
                binding["base"],
                binding["operation"],
                *commits,
                upload=bundle,
            )
        )
    if result["head"] != head:
        raise RuntimeError("The sync response does not match the requested revision.")
    if "report" in result:
        print(result["report"])
    if result["merged"]:
        binding["base"] = head
        binding.pop("pending", None)
        merged = f" by merging PR #{result['number']}" if "number" in result else ""
        content = "the content of " if result.get("joined") else ""
        print(f"Updated {alias} on Forgejo main to {content}{head}{merged}.")
    elif result.get("closed"):
        binding.pop("pending", None)
        print(f"Sync PR for {alias} at {head} was closed without merging.")
    else:
        binding["pending"] = head
        print(waiting(alias, result))
    atomic_json(record, binding)


def waiting(alias: str, result: dict[str, Any]) -> str:
    pull = f"{result['owner']}/{alias} PR #{result['number']}"
    review = result.get("review", "")
    if review == "changes_requested":
        return (
            f"A reviewer requested changes on {pull} in sandbox Forgejo. Sync a "
            "corrected revision, or close the pull request to keep the current main."
        )
    # The guest sends check verdicts only after approval on this commit.
    check = {
        "check_pending": "campo/check is pending. Wait for it to pass",
        "check_failure": "campo/check failed. Open the check in Forgejo for details",
        "check_error": "campo/check reported an error. Check the Forgejo run logs",
    }.get(review)
    if check:
        return (
            f"{pull} in sandbox Forgejo is approved, but {check}. "
            "Run this command again when campo/check passes."
        )
    asked = (
        f"Paperclip task {result['task']} asks the lead to arrange it"
        if result.get("task")
        else "Ask a teammate with write access to review it"
    )
    return (
        f"{pull} in sandbox Forgejo needs an approval. {asked}. Run this "
        "command again once it is approved: it merges the pull request and records "
        "the new base."
    )


def selections(entries: list[str], value_name: str) -> dict[str, str]:
    selected = {}
    for entry in entries:
        alias, separator, value = entry.partition("=")
        name(alias)
        if not separator or not value or alias in selected:
            raise ValueError(f"Specify each repository once as NAME={value_name}.")
        selected[alias] = value
    return selected


def exportable(lab: "Sandbox", alias: str) -> tuple[str, str]:
    """The recorded base and operation of an import that is ready to export."""
    record = lab.repository_state / (name(alias) + ".json")
    if not record.is_file():
        raise ValueError(f"Import {alias} before exporting its branches.")
    binding = json.loads(record.read_text())
    if not binding["ready"]:
        raise ValueError(f"Finish importing {alias} before exporting its branches.")
    if "pending" in binding:
        raise ValueError(
            f"Rerun the pending repository sync for {alias} after merging "
            "or closing its Forgejo pull request before exporting."
        )
    return oid(binding["base"]), binding["operation"]


def export_branch(
    lab: "Sandbox",
    alias: str,
    selection: tuple[str, str],
    stage: Path,
    destination: Path,
) -> dict[str, str]:
    """Export one branch and import its verified bundle into an empty directory."""
    branch, head = selection
    base, operation = exportable(lab, alias)
    bundle = stage / (alias + ".bundle")
    lab.repo("export", alias, base, operation, branch, head, download=bundle)
    tree = validate_bundle(bundle, base, head, destination)
    return {"branch": branch, "base": base, "head": head, "tree": tree}


def export(
    lab: "Sandbox", references: list[str], expectations: list[str], destination: Path
) -> None:
    if destination.exists() or destination.is_symlink():
        raise ValueError("Choose a new directory for the exported handoff.")
    branches = selections(references, "BRANCH")
    heads = {
        alias: oid(sha) for alias, sha in selections(expectations, "COMMIT").items()
    }
    if branches.keys() != heads.keys():
        raise ValueError("Supply one --expect NAME=COMMIT for every --ref NAME=BRANCH.")
    records = {}
    with TemporaryDirectory(dir=destination.parent) as temp:
        stage = Path(temp) / "handoff"
        stage.mkdir()
        for alias, branch in branches.items():
            with TemporaryDirectory() as verify:
                records[alias] = export_branch(
                    lab, alias, (branch, heads[alias]), stage, Path(verify)
                )
        atomic_json(stage / "repos.json", {"version": 1, "repositories": records})
        stage.rename(destination)
    print(f"Exported {len(records)} repositories to {destination}.")


def dispatch(lab: "Sandbox", args: argparse.Namespace) -> None:
    if args.repo_action == "add":
        add(lab, args.alias, args.source.resolve(), args.ref, args.access_config)
    elif args.repo_action == "sync":
        sync(lab, args.alias, args.source.resolve(), args.ref)
    else:
        export(lab, args.ref, args.expect, args.out.absolute())


def arguments(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="repo_action", required=True)
    for action, description in (
        ("add", "Seed a private sandbox Forgejo repository"),
        (
            "sync",
            "Propose a fast-forward update through a sandbox Forgejo pull request",
        ),
    ):
        repository = actions.add_parser(action, help=description)
        if action == "add":
            repository.add_argument(
                "--access-config",
                type=Path,
                help="sandbox YAML with access rules for this import",
            )
        repository.add_argument("name", help="sandbox name")
        repository.add_argument("alias", help="repository name in Forgejo")
        repository.add_argument("source", type=Path, help="local Git checkout")
        repository.add_argument(
            "--ref", required=True, help="commit or ref from the checkout"
        )
    export_parser = actions.add_parser(
        "export", help="Export committed Forgejo branches"
    )
    export_parser.add_argument("name", help="sandbox name")
    export_parser.add_argument(
        "--ref", action="append", required=True, metavar="NAME=BRANCH"
    )
    export_parser.add_argument(
        "--expect", action="append", required=True, metavar="NAME=COMMIT"
    )
    export_parser.add_argument("--out", type=Path, required=True)
    collect_parser = actions.add_parser(
        "collect", help="Read a handoff into local bare Git repositories"
    )
    collect_parser.add_argument("handoff", type=Path)
    collect_parser.add_argument("--into", type=Path, required=True)
    collect_parser.add_argument(
        "--author-from",
        type=Path,
        metavar="CHECKOUT",
        help="create a submission branch using a trusted local checkout's Git identity",
    )
