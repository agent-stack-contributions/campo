#!/usr/bin/env python3
"""Serve typed organization intents over an operator-only Unix socket."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import socket
import socketserver
import sqlite3
import sys
import threading
import uuid
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from typing import Any, cast

# Isolated Python trusts only this operator-installed directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ad_hoc import FOLLOWUP_PREFIX
from board_zulip import ZulipAuthority
from control import MAX_FRAME, Control, Rejected, canon, exact, load

SYNC_SECONDS = 30
PUBLISHED_RECORDS = ("objective-", "decision-", "commitment-")


class Board:  # pylint: disable=too-many-instance-attributes
    port = 3100
    meeting_parent: str | None = None

    def __init__(
        self,
        control: Control,
        company: str,
        project: str,
        credential: str,
        web_url: str,
    ) -> None:
        self.control = control
        self.company = str(uuid.UUID(company))
        self.project = str(uuid.UUID(project))
        self.credential = credential
        self.web_url = web_url.rstrip("/")
        self.lock = threading.Lock()

    def api(self, route: str, method: str = "GET", body: Any = None) -> Any:
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=8)) as client:
            client.request(
                method,
                route,
                canon(body).encode() if body is not None else None,
                {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.credential}",
                },
            )
            response = client.getresponse()
            if not 200 <= response.status < 300:
                raise OSError(f"Paperclip returned HTTP {response.status}")
            return json.load(response)

    def flush(self) -> Any:
        with self.lock, closing(self.control.connect()) as db:
            route = f"/api/companies/{self.company}/issues"
            records = [
                row
                for row in db.execute(
                    "SELECT id,title,description,delivered FROM outbox ORDER BY rowid"
                )
                if row[0].startswith(PUBLISHED_RECORDS)
            ]
            self.deliver_meetings(db, route, records)
            records = [row for row in records if not row[0].startswith(FOLLOWUP_PREFIX)]
            if records:
                issues = self.api(f"{route}?projectId={self.project}")
                by_marker = {
                    line: issue
                    for issue in issues
                    for line in (issue.get("description") or "").splitlines()
                    if line.startswith(
                        ("[agent-organization ", "Zulip discussion and vote: ")
                    )
                }
                for key, title, description, delivered in records:
                    board_commitment = key.startswith("commitment-board-")
                    marker = (
                        description.splitlines()[-1]
                        if board_commitment
                        else f"[agent-organization {key}]"
                    )
                    issue = by_marker.get(marker)
                    if delivered and issue and delivered == issue["identifier"]:
                        continue
                    if issue is None:
                        suffix = hashlib.sha256(key.encode()).hexdigest()[:10]
                        kind = key.split("-", 1)[0]
                        status = (
                            "todo" if kind in {"objective", "commitment"} else "done"
                        )
                        issue = self.api(
                            route,
                            "POST",
                            {
                                "title": title
                                if board_commitment
                                else f"{title} · {suffix}",
                                "description": description
                                if board_commitment
                                else f"{marker}\n\n{description}",
                                "status": status,
                                "projectId": self.project,
                            },
                        )
                        if marker not in (issue.get("description") or "").splitlines():
                            raise RuntimeError(
                                "Paperclip acknowledged a different issue"
                            )
                        by_marker[marker] = issue
                    with db:
                        db.execute(
                            "UPDATE outbox SET delivered=? WHERE id=?",
                            (issue["identifier"], key),
                        )
            return {
                key: identifier
                for key, identifier in db.execute("SELECT id,delivered FROM outbox")
                if key.startswith(PUBLISHED_RECORDS)
            }

    def deliver_meetings(
        self, db: sqlite3.Connection, route: str, records: list[Any]
    ) -> None:
        # A task bridge key can file under its assigned parent. Paperclip
        # inherits the project from that parent and can replay a lost response.
        scope = (
            {"parentId": self.meeting_parent}
            if self.meeting_parent
            else {"projectId": self.project}
        )
        for key, title, description, delivered in records:
            if not key.startswith(FOLLOWUP_PREFIX) or delivered:
                continue
            session = load(db, "board-session", key.removeprefix(FOLLOWUP_PREFIX))
            issue = self.api(
                route,
                "POST",
                {
                    "title": title,
                    "description": description,
                    "status": "todo",
                    **scope,
                    "assigneeAgentId": session["assignee"],
                    "idempotencyKey": key,
                    "allowDuplicate": True,
                },
            )
            if (
                issue.get("projectId") != self.project
                or (
                    self.meeting_parent and issue.get("parentId") != self.meeting_parent
                )
                or issue.get("assigneeAgentId") != session["assignee"]
                or description != issue.get("description")
            ):
                raise RuntimeError(
                    "Paperclip acknowledged a different meeting follow-up"
                )
            with db:
                db.execute(
                    "UPDATE outbox SET delivered=? WHERE id=?",
                    (issue["identifier"], key),
                )


def synchronize(board: Board, zulip: ZulipAuthority | None) -> None:
    import time

    while True:
        try:
            board.flush()
        except (OSError, ValueError, KeyError, RuntimeError):
            # Retain the outbox while Paperclip is unavailable.
            pass
        if zulip:
            try:
                zulip.synchronize()
            except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error):
                logging.exception(
                    "Board synchronization failed; the next cycle will retry"
                )
        time.sleep(SYNC_SECONDS)


class Dispatch(socketserver.StreamRequestHandler):
    timeout = 10

    def handle(self) -> None:
        try:
            raw = self.rfile.readline(MAX_FRAME + 1)
            if not raw.endswith(b"\n") or len(raw) > MAX_FRAME:
                raise Rejected("invalid request frame")
            request = json.loads(raw)
            exact(request, "actor command body")
            body = self.dispatch(request)
            reply = {"ok": True, "result": body}
        except Rejected as error:
            reply = {"ok": False, "error": str(error)}
        except (TypeError, AttributeError, ValueError):
            reply = {"ok": False, "error": "malformed request"}
        except (OSError, KeyError, RuntimeError, sqlite3.Error):
            reply = {"ok": False, "error": "organization dependency unavailable"}
        self.wfile.write((canon(reply) + "\n").encode())

    def dispatch(self, request: dict[str, Any]) -> Any:
        server = cast(Server, self.server)
        actor = request["actor"]
        command = request["command"]
        if command == "submit":
            intent = request["body"]
            if (
                server.zulip
                and isinstance(intent.get("action"), str)
                and intent["action"].startswith("board-")
            ):
                body = server.zulip.governance.submit(actor, intent)
            else:
                body = server.control.submit(actor, intent)
        elif command == "snapshot":
            body = server.control.snapshot(actor)
            if server.zulip and actor in {"chair", server.zulip.governance.runner}:
                body["board"] = server.zulip.governance.snapshot()
            if actor in {"chair", "chief-of-staff"}:
                try:
                    body["paperclip"] = server.board.flush()
                    body["paperclip_company_url"] = server.board.web_url
                    body["board_coverage"] = "fresh"
                except (OSError, ValueError, RuntimeError, KeyError):
                    body["board_coverage"] = "coverage-warning"
        elif command == "sync" and actor == "chair":
            body = server.board.flush()
        else:
            raise Rejected("command unavailable")
        return body


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    control: Control
    board: Board
    zulip: ZulipAuthority | None


def call(path: str | Path, actor: Any, command: str, body: Any) -> Any:
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(45)
        client.connect(str(path))
        client.sendall(
            (canon({"actor": actor, "command": command, "body": body}) + "\n").encode()
        )
        with client.makefile("rb") as reply:
            return json.loads(reply.readline(4 * 1024 * 1024))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--socket", type=Path, default=Path("/srv/agent-organization/control.sock")
    )
    commands = parser.add_subparsers(dest="operation", required=True)
    daemon = commands.add_parser("serve")
    daemon.add_argument("--database", required=True)
    daemon.add_argument("--policy", required=True)
    daemon.add_argument("--paperclip-company", required=True)
    daemon.add_argument("--paperclip-project", required=True)
    daemon.add_argument("--paperclip-web-url", required=True)
    daemon.add_argument("--paperclip-port", type=int, default=3100)
    daemon.add_argument("--paperclip-board-parent", default="")
    daemon.add_argument("--zulip-layout", type=Path)
    daemon.add_argument("--zulip-certificate", type=Path)
    client = commands.add_parser("call")
    client.add_argument("actor")
    client.add_argument("command", choices=["submit", "snapshot", "sync"])
    opts = parser.parse_args()
    if opts.operation == "serve":
        if not 1 <= opts.paperclip_port <= 65535:
            parser.error("Paperclip port must be between 1 and 65535")
        credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
        credential = (credentials / "paperclip.token").read_text().strip()
        opts.socket.unlink(missing_ok=True)
        with Server(str(opts.socket), Dispatch) as server:
            opts.socket.chmod(0o600)
            server.control = Control(opts.database, opts.policy)
            server.board = Board(
                server.control,
                opts.paperclip_company,
                opts.paperclip_project,
                credential,
                opts.paperclip_web_url,
            )
            server.board.port = opts.paperclip_port
            if opts.paperclip_board_parent:
                server.board.meeting_parent = str(
                    uuid.UUID(opts.paperclip_board_parent)
                )
            server.zulip = None
            if opts.zulip_layout:
                token = (
                    (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "board-zulip.token")
                    .read_text()
                    .strip()
                )
                server.zulip = ZulipAuthority(
                    server.control,
                    json.loads(opts.zulip_layout.read_text()),
                    token,
                    str(opts.zulip_certificate),
                    opts.paperclip_web_url,
                )
            threading.Thread(
                target=synchronize, args=(server.board, server.zulip), daemon=True
            ).start()
            server.serve_forever()
    else:
        import sys

        raw = (
            sys.stdin.buffer.read(MAX_FRAME + 1) if opts.command == "submit" else b"{}"
        )
        if len(raw) > MAX_FRAME:
            parser.error("request too large")
        reply = call(opts.socket, opts.actor, opts.command, json.loads(raw))
        print(json.dumps(reply, indent=2))
        raise SystemExit(0 if reply["ok"] else 1)


if __name__ == "__main__":
    main()
