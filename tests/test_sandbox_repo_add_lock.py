"""The first repository import hires peers without blocking the capacity service."""

import io
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

from control_plane.sandbox import (
    access_check,
    forge,
    organization,
    repository_access,
    team,
)


def test_repo_add_frees_the_deployment_lock_only_for_the_hire(tmp_path, monkeypatch):
    """capacity.grow() takes this lock in another process while a hire waits."""
    steps = []

    def record(step):
        def contender():
            try:
                with team.deployment_lock(tmp_path, blocking=False):
                    steps.append((step, "free"))
            except BlockingIOError:
                steps.append((step, "locked"))

        def run(*_args, **_kwargs):
            # The lock is re-entrant in its own thread, so ask from another one.
            worker = threading.Thread(target=contender)
            worker.start()
            worker.join(timeout=5)

        return run

    monkeypatch.setattr(forge, "PRIVATE", tmp_path)
    monkeypatch.setattr(forge, "local_forge", Mock())
    monkeypatch.setattr(forge, "add", Mock())
    monkeypatch.setattr(forge, "finish_board", record("board"))
    repository = SimpleNamespace(owner=team.ORGANIZATION, actions=False)
    monkeypatch.setattr(forge, "admission", lambda *_args, **_kwargs: repository)
    monkeypatch.setattr(repository_access, "saved", lambda _directory: {})
    monkeypatch.setattr(repository_access, "configure", record("access"))
    monkeypatch.setattr(repository_access, "refresh", record("refresh"))
    monkeypatch.setattr(organization, "merger_login", Mock())
    monkeypatch.setattr(organization, "protect", record("protect"))
    monkeypatch.setattr(organization, "enroll", record("hire"))
    monkeypatch.setattr(access_check, "apply", record("check"))
    monkeypatch.setattr(
        "sys.argv", ["forge", "add", "3000", "my-app", "a" * 40, "app.bundle"]
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(["operation"])))
    forge.main()
    assert steps == [
        ("access", "locked"),
        ("protect", "locked"),
        ("hire", "free"),
        ("access", "locked"),
        ("refresh", "locked"),
        ("check", "locked"),
        ("board", "free"),
    ]
