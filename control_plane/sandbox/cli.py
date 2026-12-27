"""Manage a named Campo-owned Lima guest from the release checkout."""

import argparse
import fcntl
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

from control_plane.sandbox import (
    handoff,
    install_time,
    lifecycle,
    preflight,
    runner_memory,
    runner_vm,
    testenv,
    update,
)
from control_plane.sandbox.cache import image_source
from control_plane.sandbox.instance import Sandbox as Sandbox
from control_plane.sandbox.release import GUEST as GUEST
from control_plane.sandbox.vm import (
    DEFAULT_DRAIN_TIMEOUT,
    MAX_DRAIN_TIMEOUT,
    DrainOptions,
    list_sandboxes,
)
from control_plane.sandbox.vm import (
    REPO as REPO,
)
from control_plane.sandbox.vm import (
    SANDBOX_NAME as SANDBOX_NAME,
)
from control_plane.sandbox.vm import (
    claimed_ports as claimed_ports,
)
from control_plane.sandbox.vm import (
    command as command,
)
from control_plane.sandbox.vm import (
    lima_config as lima_config,
)
from control_plane.sandbox.vm import (
    ports as ports,
)


def git_author(checkout: Path) -> tuple[str, str]:
    identity = (
        command(
            [
                "git",
                "-C",
                str(checkout),
                "-c",
                "user.useConfigOnly=true",
                "var",
                "GIT_AUTHOR_IDENT",
            ],
            capture=True,
        )
        .decode()
        .strip()
    )
    author, separator, _date = identity.rpartition("> ")
    name, email_separator, email = author.rpartition(" <")
    if not (separator and email_separator and name and email):
        raise ValueError(
            "Set your Git user.name and user.email in the author checkout."
        )
    return name, email


def _main_repo() -> None:
    parser = argparse.ArgumentParser(
        prog="campo sandbox repo", description=handoff.__doc__
    )
    handoff.arguments(parser)
    args = parser.parse_args(sys.argv[3:])
    if args.repo_action == "collect":
        os.umask(0o077)
        try:
            author = (
                git_author(args.author_from.resolve()) if args.author_from else None
            )
            handoff.collect(args.handoff.resolve(), args.into.absolute(), author=author)
        except (
            RuntimeError,
            OSError,
            ValueError,
            KeyError,
            subprocess.SubprocessError,
        ) as error:
            parser.exit(1, f"Campo: {error}\n")
        return
    args.action = "repo"
    operate(parser, args)


def main() -> None:
    if sys.argv[1:3] == ["sandbox", "repo"]:
        _main_repo()
        return
    parser = argparse.ArgumentParser(prog="campo", description=__doc__)
    parser.add_argument("scope", choices=["sandbox"])
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="List saved sandboxes and their VM status")
    descriptions = {
        "up": "Start or resume the last applied settings",
        "review": "Show applied settings or compare a YAML file",
        "preflight": "Check this host and a YAML file before apply, changing nothing",
        "apply": "Create or update a sandbox from YAML",
        "update": "Show merged work and apply it after you confirm the commit",
        "recover": "Restore an interrupted upgrade",
        "status": "Show VM and apply status",
        "doctor": "Check credentials, review gate and tooling without changing anything",
        "credentials": "Print the private sign-in details",
        "stop": "Stop the VM without deleting data",
        "destroy": "Delete the VM and its data",
    }
    for action, description in descriptions.items():
        sub = actions.add_parser(action, help=description)
        sub.add_argument("name")
        if action == "review":
            sub.add_argument("file", nargs="?", type=Path)
        if action in ("apply", "preflight", "update"):
            sub.add_argument("file", type=Path)
        if action == "update":
            # The default must equal the alias Campo was imported under. The fetch and the
            # check both read the record <alias>.json, so another name finds no record or
            # follows a different repository. Before changing it, run the update tests and
            # `campo sandbox update` without --repo on a sandbox that has Campo imported.
            sub.add_argument(
                "--repo",
                default="campo",
                metavar="REPOSITORY",
                help="the sandbox repository that holds Campo (default: %(default)s)",
            )
        if action == "apply":
            sub.add_argument(
                "--build-local",
                action="store_true",
                help="skip the Paperclip registry pull",
            )
            sub.add_argument(
                "--install-timeout",
                type=install_timeout,
                default=install_time.DEFAULT,
                metavar="SECONDS",
                help="installation command limit (default: %(default)s seconds)",
            )
            sub.add_argument(
                "--keep-failed",
                action="store_true",
                help="leave a failed upgrade in place for inspection instead of "
                "restoring the snapshot; run recover afterwards",
            )
        if action in ("stop", "apply", "recover"):
            sub.add_argument(
                "--drain-timeout",
                type=drain_timeout,
                default=DEFAULT_DRAIN_TIMEOUT,
                metavar="SECONDS",
                help="seconds to wait for Paperclip runs (default: %(default)s; 0 checks once)",
            )
            sub.add_argument(
                "--force",
                action="store_true",
                help="skip the wait and risk interrupting active runs",
            )
        if action == "destroy":
            sub.add_argument(
                "--yes", action="store_true", help="confirm VM and data deletion"
            )
    repo = actions.add_parser("repo", help="Import and export repository handoffs")
    handoff.arguments(repo)
    test = actions.add_parser("test", help="Manage a shared disposable test VM")
    testenv.arguments(test)
    runner = actions.add_parser(
        "runner", help="Manage the Forgejo Actions Runner VM (x86-64 Linux KVM)"
    )
    runner_vm.arguments(runner)
    shared = actions.add_parser("files", help="Show the folders shared with a sandbox")
    shared.add_argument("name")
    knowledge = actions.add_parser("vault", help="Export the shared knowledge vault")
    export = knowledge.add_subparsers(dest="vault_action", required=True).add_parser(
        "export"
    )
    export.add_argument("name")
    export.add_argument("--out", type=Path, required=True, metavar="FOLDER")
    task = actions.add_parser(
        "task", help="Give the team a task or a comment as the owner"
    )
    task.add_argument("name")
    target = task.add_mutually_exclusive_group(required=True)
    target.add_argument("--to", metavar="AGENT", help='a team agent\'s name, or "lead"')
    target.add_argument(
        "--comment-on", metavar="TASK", help="a task identifier such as CAM-16"
    )
    task.add_argument("--title", help="the task title, required with --to")
    task.add_argument(
        "--body-file",
        type=Path,
        required=True,
        metavar="FILE",
        help="Markdown text, or - to read standard input",
    )
    people = actions.add_parser("staff", help="List, hire or retire team agents")
    staff_commands(people)
    args = parser.parse_args()
    if args.action == "task" and args.to and not args.title:
        parser.error("Give the task a --title.")
    operate(parser, args)


def install_timeout(value: str) -> int:
    try:
        return install_time.seconds(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def drain_timeout(value: str) -> int:
    seconds = int(value)
    if not 0 <= seconds <= MAX_DRAIN_TIMEOUT:
        raise argparse.ArgumentTypeError(
            f"Choose a drain timeout from 0 to {MAX_DRAIN_TIMEOUT} seconds."
        )
    return seconds


def operate(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.action != "list" and not re.fullmatch(SANDBOX_NAME, args.name):
        parser.error("Use a name with 1 to 16 lowercase letters, digits or hyphens.")
    lima = shutil.which("limactl")
    # Preflight reports missing host tools itself, with the fix.
    if not lima and args.action not in ("list", "review", "preflight"):
        parser.error("Install Lima 2.3 or later and QEMU before running this command.")
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    home = (state_home / "campo").resolve()
    os.environ["LIMA_HOME"] = str(home / "vm")
    try:
        if args.action == "list":
            list_sandboxes(home, lima)
            return
        if args.action in ("status", "preflight"):
            # Apply holds the exclusive host lock. Status and preflight are read-only.
            dispatch(Sandbox(lima or "limactl", home, "campo-" + args.name), args)
            return
        os.umask(0o077)
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (home / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            dispatch(Sandbox(lima or "limactl", home, "campo-" + args.name), args)
    except (
        RuntimeError,
        OSError,
        ValueError,
        KeyError,
        subprocess.SubprocessError,
        tarfile.TarError,
    ) as error:
        parser.exit(1, f"Campo: {error}\n")


def dispatch(lab: Sandbox, args: argparse.Namespace) -> None:
    if args.action in ("stop", "apply", "recover"):
        lab.drain_options = DrainOptions(args.drain_timeout, args.force)
    match args.action:
        case "review":
            lifecycle.review(lab, args.file)
            return
        case "preflight":
            preflight.run(lab, args.file)
            return
        case "apply":
            lab.install_waits = install_time.Waits(args.install_timeout)
            lab.image_source = image_source(build_local=args.build_local)
            lifecycle.apply(lab, args.file, keep_failed=args.keep_failed)
            return
        case "recover":
            lifecycle.recover(lab)
            return
        case "up":
            lab.up()
            return
    if lab.pending.exists() and args.action in (
        "repo",
        "credentials",
        "test",
        "runner",
        "vault",
        "files",
        "task",
        "staff",
        "doctor",
        "update",
    ):
        raise RuntimeError(
            "Complete the outstanding apply or recover before accessing the sandbox."
        )
    if not lab.state.is_file() and not lab.pending.is_file():
        raise RuntimeError(f"No Campo sandbox named {args.name}.")
    if args.action == "staff":
        lab.staff(staff_request(args))
        return
    dispatch_existing(lab, args)


def staff_commands(people: argparse.ArgumentParser) -> None:
    """The `staff <list|add|remove> <name>` command line, matching sibling subcommands."""
    jobs = people.add_subparsers(dest="staff_action", required=True)
    listing = jobs.add_parser(
        "list", help="Show who is staffed, from the Paperclip record"
    )
    listing.add_argument("name", help="sandbox name")
    listing.add_argument("--all", action="store_true", help="include retired agents")
    listing.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="output format (default: text)",
    )
    hiring = jobs.add_parser("add", help="Hire one agent through the staffing path")
    hiring.add_argument("name", help="sandbox name")
    hiring.add_argument(
        "--name",
        dest="agent_name",
        required=True,
        metavar="NAME",
        help="the agent's display name",
    )
    hiring.add_argument(
        "--identity", required=True, metavar="SLUG", help="a stable slug"
    )
    hiring.add_argument("--role", help="a role pool from the sandbox policy")
    hiring.add_argument(
        "--access", help="the native Paperclip role that maps Forgejo access"
    )
    hiring.add_argument("--seniority", help="junior, standard or senior")
    hiring.add_argument("--model", help="a model key from the sandbox catalog")
    hiring.add_argument(
        "--instructions",
        type=Path,
        metavar="FILE",
        help="SOUL text that replaces the default instructions",
    )
    hiring.add_argument(
        "--can-hire", action="store_true", help="let this agent create agents"
    )
    hiring.add_argument(
        "--reports-to", metavar="IDENTITY", help="another agent's identity"
    )
    removing = jobs.add_parser("remove", help="Retire an agent and revoke its access")
    removing.add_argument("name", help="sandbox name")
    removing.add_argument("identity", metavar="IDENTITY", help="the identity to retire")
    removing.add_argument(
        "--reassign-to",
        metavar="IDENTITY",
        help="hand this agent's reports to another identity first",
    )


def staff_request(args: argparse.Namespace) -> dict[str, Any]:
    """The request the guest acts on; the host only parses the command line."""
    if args.staff_action == "list":
        return {
            "action": "list",
            "all": args.all,
            "json": args.format == "json",
        }
    if args.staff_action == "remove":
        return {
            "action": "remove",
            "identity": args.identity,
            "reassign_to": args.reassign_to,
        }
    request: dict[str, Any] = {
        "action": "add",
        "identity": args.identity,
        "name": args.agent_name,
        "can_hire": args.can_hire,
        "instructions": args.instructions.read_text() if args.instructions else None,
    }
    for key in ("role", "access", "seniority", "model", "reports_to"):
        value = getattr(args, key)
        if value:
            request[key] = value
    return request


def task_request(args: argparse.Namespace) -> dict[str, str]:
    path = args.body_file
    request = {"body": sys.stdin.read() if str(path) == "-" else path.read_text()}
    if args.to:
        return request | {"to": args.to, "title": args.title}
    return request | {"issue": args.comment_on}


def confirmed_destroy(lab: Sandbox, args: argparse.Namespace) -> None:
    if args.yes or input(f"Delete {args.name} and all its sandbox data? [y/N] ") == "y":
        lab.destroy()


def dispatch_existing(lab: Sandbox, args: argparse.Namespace) -> None:
    match args.action:
        case "repo":
            handoff.dispatch(lab, args)
        case "test" | "runner":
            (testenv if args.action == "test" else runner_memory).dispatch(lab, args)
        case "files":
            lab.show_files()
        case "vault":
            lab.export_vault(args.out.absolute())
        case "task":
            lab.owner_task(task_request(args))
        case "doctor" | "status" | "stop":
            getattr(lab, args.action)()
        case "credentials":
            lab.urls()
            print("\nSign-in credentials", flush=True)
            # Stream directly to stdout. Capturing would unnecessarily retain the secrets.
            lab.guest("cat", GUEST + "/private/credentials.txt")
        case "update":
            # It applies the commit, so it takes the same image source as `apply`.
            lab.image_source = image_source()
            update.run(lab, args.repo, args.file)
        case "destroy":
            confirmed_destroy(lab, args)
