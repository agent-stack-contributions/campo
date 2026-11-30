"""Manage a named Campo-owned Lima guest from the release checkout."""

import argparse
import errno
import fcntl
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, BinaryIO
from uuid import uuid4

from sandbox import handoff
from sandbox.health import check_forwarded, check_host_model, endpoint_key

REPO = Path(__file__).resolve().parent.parent
GUEST = "/home/campo.guest/.local/share/campo"


def command(
    args: list[str],
    *,
    capture: bool = False,
    data: bytes | None = None,
    source: BinaryIO | None = None,
    output: BinaryIO | None = None,
) -> bytes:
    return (
        subprocess.run(  # noqa: S603 -- fixed executables and argument lists, no shell
            args,
            cwd=REPO,
            check=True,
            stdin=source,
            stdout=subprocess.PIPE if capture else output,
            input=data,
            timeout=2700,
        ).stdout
        or b""
    )


def ports() -> dict[str, int]:
    reserved = []
    try:
        for _ in range(3):
            sock = socket.socket()
            reserved.append(sock)
            sock.bind(("127.0.0.1", 0))
        return {
            label: sock.getsockname()[1]
            for label, sock in zip(
                ("paperclip", "zulip", "forgejo"), reserved, strict=True
            )
        }
    finally:
        for sock in reserved:
            sock.close()


def port_conflict(service: str, port: int) -> RuntimeError:
    return RuntimeError(
        f"{service} host port 127.0.0.1:{port} is in use. "
        "Free the port or use a new sandbox name."
    )


def require_free_ports(bindings: dict[str, int]) -> None:
    for service, port in bindings.items():
        with socket.socket() as sock:
            # A previously stopped VM may still have closed connections in TIME_WAIT.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
                sock.listen()
            except OSError as error:
                if error.errno == errno.EADDRINUSE:
                    raise port_conflict(service, port) from error
                raise


def lima_config(bindings: dict[str, int], image: Path | None = None) -> str:
    # JSON is also YAML. Only forward the three declared user-facing listeners.
    forwards = [
        {
            "guestIP": "127.0.0.1",
            "hostIP": "127.0.0.1",
            "guestPort": port,
            "hostPort": port,
        }
        for port in bindings.values()
    ]
    template = (REPO / "qualification/ci/ubuntu-24.04.yaml").read_text()
    before, probes, after = template.partition("\nprobes:\n")
    if not probes:
        raise RuntimeError("The Ubuntu Lima template is missing its probes section.")
    if image is None:
        base = (
            before + "\n  - mode: system\n    script: |\n"
            "      #!/bin/sh\n      printf '%s\\n' lima > /etc/campo-sandbox"
        )
    else:
        header, images_key, _ = before.partition("\nimages:\n")
        if not images_key:
            raise RuntimeError(
                "The Ubuntu Lima template is missing its images section."
            )
        fields = image.with_suffix(image.suffix + ".sha256").read_text().split()
        if (
            not image.is_file()
            or not fields
            or not re.fullmatch(r"[a-f0-9]{64}", fields[0])
        ):
            raise RuntimeError("A prepared disk needs its SHA-256 file beside it.")
        images = [
            {
                "location": image.as_uri(),
                "arch": "x86_64",
                "digest": "sha256:" + fields[0],
            }
        ]
        base = (
            header
            + "\nimages: "
            + json.dumps(images)
            + "\nmounts: []\ncontainerd: {system: false, user: false}"
        )
    return (
        base + probes + after + "\nuser: {name: campo, uid: 1000, shell: /bin/bash}\n"
        "propagateProxyEnv: false\nportForwards: "
        + json.dumps(
            [
                *forwards,
                {
                    "guestIP": "0.0.0.0",  # noqa: S104 -- ignore rule, not a listener
                    "guestIPMustBeZero": False,
                    "proto": "any",
                    "ignore": True,
                },
            ]
        )
        + "\n"
    )


class Sandbox:
    def __init__(self, lima: str, home: Path, name: str) -> None:
        self.lima = lima
        self.name = name
        self.state = home / (name + ".json")
        self.template = self.state.with_suffix(".yaml")

    def run(
        self, *args: str, capture: bool = False, data: bytes | None = None
    ) -> bytes:
        return command([self.lima, *args], capture=capture, data=data)

    def guest(
        self, *args: str, capture: bool = False, data: bytes | None = None
    ) -> bytes:
        return self.run(
            "shell",
            "--workdir=/home/campo.guest",
            self.name,
            *args,
            capture=capture,
            data=data,
        )

    def repo(
        self,
        action: str,
        alias: str,
        commit: str,
        *extra: str,
        upload: Path | None = None,
        download: Path | None = None,
    ) -> str:
        if self.instance_status() != "Running":
            raise RuntimeError("Start the sandbox before transferring a repository.")
        if upload is not None:
            self.guest(
                "env",
                f"PYTHONPATH={GUEST}/source",
                "python3",
                "-c",
                "from sandbox.forge import lock; lock()",
            )
        directory = self.guest("mktemp", "-d", capture=True).decode().strip()
        remote = directory + "/handoff.bundle"
        shell = [self.lima, "shell", "--workdir=/tmp", self.name]
        try:
            if upload is not None:
                with upload.open("rb") as source, open(os.devnull, "wb") as sink:
                    command([*shell, "tee", remote], source=source, output=sink)
            result = self.guest(
                "env",
                f"PYTHONPATH={GUEST}/source",
                "python3",
                "-m",
                "sandbox.forge",
                action,
                str(self.read()["ports"]["forgejo"]),
                alias,
                commit,
                remote,
                capture=True,
                data=json.dumps(extra).encode(),
            )
            if download is not None:
                with download.open("wb") as output:
                    command([*shell, "cat", remote], output=output)
            return result.decode()
        finally:
            self.guest("rm", "-r", "--", directory)

    def instance_status(self) -> str | None:
        return next(
            (
                str(row["status"])
                for row in map(
                    json.loads, self.run("list", "--json", capture=True).splitlines()
                )
                if row["name"] == self.name
            ),
            None,
        )

    def read(self) -> dict[str, Any]:
        value: dict[str, Any] = json.loads(self.state.read_text())
        return value

    def preflight(self, image: Path | None, model: dict[str, Any] | None) -> None:
        if not self.state.exists():
            if shutil.disk_usage(self.state.parent).free < 28 * 1024**3:
                raise RuntimeError(
                    "The first boot needs at least 28 GiB free for the guest and images."
                )
            git = shutil.which("git")
            if not git:
                raise RuntimeError("Git is needed to read the release checkout.")
            revision = (
                command([git, "rev-parse", "HEAD"], capture=True).decode().strip()
            )
            if model is not None:
                check_host_model(model["name"], model["port"], endpoint_key(model))
            self.create(revision, image, model)
        elif image is not None and self.read().get("base") != str(image):
            raise RuntimeError("Use a new sandbox name to select another base.")

        if model is not None and self.read().get("model") != model:
            raise RuntimeError("Use a new sandbox name to select another model.")

    def up(
        self, image: Path | None = None, model: dict[str, Any] | None = None
    ) -> None:
        self.preflight(image, model)
        config = self.read()
        prepared = bool(config.get("base"))
        bindings = config["ports"]
        status = self.instance_status()
        previous_log = self.forwarding_log_position()
        if status != "Running":
            require_free_ports(bindings)
        if status is None:
            self.run(
                "start",
                "--tty=false",
                "--arch=x86_64",
                "--name",
                self.name,
                str(self.template),
            )
            if not prepared:
                # Reopen SSH with the Docker group that cloud-init granted.
                self.run("stop", self.name)
                self.run("start", "--tty=false", self.name)
        elif status != "Running":
            self.run("start", "--tty=false", self.name)
        try:
            self.install()
            self.check_ready()
        except (RuntimeError, OSError, subprocess.SubprocessError):
            self.check_forwarding_conflicts(bindings, previous_log)
            raise
        self.check_forwarding_conflicts(bindings, previous_log)
        self.urls()

    def create(
        self, revision: str, image: Path | None, model: dict[str, Any] | None
    ) -> None:
        bindings = ports()
        self.template.write_text(lima_config(bindings, image))
        self.state.write_text(
            json.dumps(
                {
                    "revision": revision,
                    "ports": bindings,
                    "base": str(image) if image else None,
                    "instance_id": uuid4().hex,
                    "model": model,
                }
            )
            + "\n"
        )

    def install(self) -> None:
        config = self.read()
        git = shutil.which("git")
        if not git:
            raise RuntimeError("Git is needed to read the release checkout.")
        # Stage the exact revision with no host mounts, .git or untracked site inputs.
        payload = command([git, "archive", config["revision"]], capture=True)
        self.guest("mkdir", "-p", GUEST + "/source")
        self.guest("tar", "-xf", "-", "-C", GUEST + "/source", data=payload)
        model = config.get("model")
        guest_model = (
            {k: v for k, v in model.items() if k != "api_key_file"} if model else None
        )
        api_key = None
        if model and model.get("api_key_file"):
            # An installed guest can read the key from its own Hermes configuration.
            saved = self.guest(
                "sh",
                "-c",
                'if [ -s "$1" ] || [ -f "$2" ]; then printf saved; fi',
                "sh",
                f"{GUEST}/private/model-key",
                f"{GUEST}/private/installed",
                capture=True,
            )
            if saved != b"saved":
                api_key = endpoint_key(model)
        self.guest(
            "env",
            f"PYTHONPATH={GUEST}/source",
            f"CAMPO_REQUIRE_PREPARED={int(bool(config.get('base')))}",
            f"CAMPO_INSTANCE_ID={config.get('instance_id', '')}",
            "python3",
            "-m",
            "sandbox.install",
            json.dumps(config["ports"]),
            json.dumps(guest_model),
            # The endpoint key travels over stdin only, never the guest's argv.
            data=json.dumps({"api_key": api_key}).encode(),
        )

    def check_ready(self) -> None:
        certificate = self.guest(
            "cat", GUEST + "/private/zulip.crt", capture=True
        ).decode()
        check_forwarded(self.read()["ports"], certificate)

    @property
    def forwarding_log(self) -> Path:
        return self.state.parent / "vm" / self.name / "ha.stderr.log"

    def forwarding_log_position(self) -> tuple[int, int] | None:
        try:
            info = self.forwarding_log.stat()
        except FileNotFoundError:
            return None
        return info.st_ino, info.st_size

    def check_forwarding_conflicts(
        self, bindings: dict[str, int], previous: tuple[int, int] | None = None
    ) -> None:
        log = self.forwarding_log
        if not log.is_file():
            return
        with log.open("rb") as source:
            # A start can recreate the log. Follow the saved offset only on the same file.
            info = os.fstat(source.fileno())
            if previous and previous[0] == info.st_ino and previous[1] <= info.st_size:
                source.seek(previous[1])
            for raw_line in source:
                if b"address already in use" not in raw_line:
                    continue
                line = raw_line.decode(errors="replace")
                for service, port in bindings.items():
                    if re.search(rf"127\.0\.0\.1:{port}\b", line):
                        raise port_conflict(service, port)

    def urls(self) -> None:
        bindings = self.read()["ports"]
        print(f"Paperclip  http://127.0.0.1:{bindings['paperclip']}")
        print(f"Zulip      https://chat.campo.localhost:{bindings['zulip']}")
        print(f"Forgejo    http://127.0.0.1:{bindings['forgejo']}")

    def status(self) -> None:
        status = self.instance_status()
        print(f"{self.name}: {status or 'VM not created'}")
        if status == "Running":
            self.urls()
            self.guest(
                "env",
                f"PYTHONPATH={GUEST}/source",
                "python3",
                "-m",
                "sandbox.install",
                "--status",
            )

    @property
    def repository_state(self) -> Path:
        # Each instance gets its own admission records even when a name is reused.
        return self.state.with_suffix(f".{self.read()['instance_id']}.repos")

    def destroy(self) -> None:
        if self.instance_status() is not None:
            self.run("delete", "--force", self.name)
        self.template.unlink(missing_ok=True)
        if self.read().get("instance_id") and self.repository_state.is_dir():
            shutil.rmtree(self.repository_state)
        self.state.unlink()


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


def main() -> None:
    if sys.argv[1:3] == ["sandbox", "repo"]:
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
                handoff.collect(
                    args.handoff.resolve(), args.into.absolute(), author=author
                )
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
        return
    parser = argparse.ArgumentParser(prog="campo", description=__doc__)
    parser.add_argument("scope", choices=["sandbox"])
    parser.add_argument(
        "action", choices=["up", "status", "credentials", "stop", "destroy"]
    )
    parser.add_argument("name")
    parser.add_argument(
        "--yes", action="store_true", help="confirm VM and data deletion"
    )
    parser.add_argument(
        "--base", type=Path, help="use a prepared Campo guest disk for up"
    )
    parser.add_argument(
        "--model", help="model name from your local OpenAI-compatible server"
    )
    parser.add_argument(
        "--model-port", type=int, help="port of the model server on host loopback"
    )
    parser.add_argument(
        "--model-transport",
        choices=("chat_completions", "responses"),
        default="chat_completions",
        help=(
            "wire transport of the model endpoint: OpenAI Chat Completions "
            "(default) or OpenAI Responses for a Codex-compatible gateway"
        ),
    )
    parser.add_argument(
        "--model-api-key-file",
        type=Path,
        help=(
            "file holding the endpoint-scoped key for the model endpoint; "
            "never pass a key directly on the command line"
        ),
    )
    args = parser.parse_args()
    if (
        args.model is not None
        or args.model_port is not None
        or args.model_transport != "chat_completions"
        or args.model_api_key_file is not None
    ):
        if (
            args.action != "up"
            or not args.model
            or args.model_port is None
            or not 1 <= args.model_port <= 65535
        ):
            parser.error(
                "Use --model and --model-port (1-65535) together with sandbox up."
            )
        if (
            args.model_api_key_file is not None
            and not args.model_api_key_file.is_file()
        ):
            parser.error(
                f"--model-api-key-file {args.model_api_key_file} is not a readable "
                "file. Point it at a file containing the model endpoint key."
            )
    if args.base is not None and args.action != "up":
        parser.error("--base applies to sandbox up")
    operate(parser, args)


def operate(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,15}", args.name):
        parser.error("Use a name with 1 to 16 lowercase letters, digits or hyphens.")
    lima = shutil.which("limactl")
    if not lima:
        parser.error("Install Lima 2.3 or later and QEMU before running this command.")
    os.umask(0o077)
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    home = state / "campo"
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.environ["LIMA_HOME"] = str(home / "vm")
    lab = Sandbox(lima, home, "campo-" + args.name)
    with (home / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            dispatch(lab, args)
        except (
            RuntimeError,
            OSError,
            ValueError,
            KeyError,
            subprocess.SubprocessError,
        ) as error:
            parser.exit(1, f"Campo: {error}\n")


def build_model(args: argparse.Namespace) -> dict[str, Any] | None:
    """Model selection persisted in sandbox state and handed to the guest."""
    if not args.model:
        return None
    model: dict[str, Any] = {"name": args.model, "port": args.model_port}
    if args.model_transport != "chat_completions":
        model["transport"] = args.model_transport
    if args.model_api_key_file is not None:
        model["api_key_file"] = str(args.model_api_key_file.resolve())
    return model


def dispatch(lab: Sandbox, args: argparse.Namespace) -> None:
    if args.action == "up":
        model = build_model(args)
        lab.up(args.base.resolve() if args.base is not None else None, model)
        return
    if not lab.state.is_file():
        raise RuntimeError(f"No Campo sandbox named {args.name}.")
    match args.action:
        case "repo":
            handoff.dispatch(lab, args)
        case "status":
            lab.status()
        case "credentials":
            # Stream directly to stdout. Capturing would unnecessarily retain the secrets.
            lab.guest("cat", GUEST + "/private/credentials.txt")
        case "stop":
            lab.run("stop", lab.name)
        case "destroy":
            if (
                args.yes
                or input(f"Delete {args.name} and all its sandbox data? [y/N] ") == "y"
            ):
                lab.destroy()
