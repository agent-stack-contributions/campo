"""CAM-202: the `staff list --json` flag, from argv to the guest roster.

`--json` shipped with the sandbox staff CLI (CAM-116) and the guest already
renders the roster as JSON; `tests/test_sandbox_staff_cli.py` pins that output
contract. What was missing is a test that the *command line* parses the flag and
maps it onto the guest request. That module is at the 500-line limit, so this
sibling carries the CLI-level coverage.
"""

import argparse
import json
import sys
import threading

from control_plane.sandbox import cli, staff, team
from tests.test_sandbox_staff_cli import paperclip  # noqa: F401 (fixture)

#: The roster columns, in the order `staff list` without `--json` prints them.
COLUMNS = (
    "identity",
    "name",
    "role",
    "seniority",
    "model",
    "run_timeout_seconds",
    "access",
    "state",
    "forgejo",
)


def guest_request(argv, monkeypatch):
    """Parse `campo sandbox ...` like the CLI does and return the guest request."""
    parsed = []
    monkeypatch.setattr(cli, "operate", lambda parser, args: parsed.append(vars(args)))
    monkeypatch.setattr(sys, "argv", argv)
    cli.main()
    return cli.staff_request(argparse.Namespace(**parsed[-1]))


def test_list_sends_json_when_asked(monkeypatch):
    request = guest_request(
        ["campo", "sandbox", "staff", "list", "reference", "--format", "json"],
        monkeypatch,
    )
    assert request == {"action": "list", "all": False, "json": True}


def test_list_defaults_to_the_column_table(monkeypatch):
    request = guest_request(
        ["campo", "sandbox", "staff", "list", "reference"], monkeypatch
    )
    assert request == {"action": "list", "all": False, "json": False}


def test_json_and_all_are_independent_flags(monkeypatch):
    request = guest_request(
        ["campo", "sandbox", "staff", "list", "reference", "--all", "--format", "json"],
        monkeypatch,
    )
    assert request == {"action": "list", "all": True, "json": True}


def test_the_json_flag_drives_a_json_roster(tmp_path, paperclip, monkeypatch):  # noqa: F811
    request = guest_request(
        ["campo", "sandbox", "staff", "list", "reference", "--format", "json", "--all"],
        monkeypatch,
    )
    rows = json.loads(staff.run(tmp_path, request))
    assert [row["identity"] for row in rows] == ["lead", "reviewer"]
    # The JSON record keeps every documented column, keyed rather than padded.
    assert set(rows[0]) == {"id", "name", *COLUMNS}


def test_add_leaves_the_deployment_lock_free_for_capacity(
    tmp_path,
    paperclip,  # noqa: F811
    monkeypatch,
):
    # Paperclip's preparing step calls capacity.grow() in another process while
    # the hire waits, so the hire must not hold the deployment lock.
    private = tmp_path.parent
    outcome = []

    def hiring(*_args):
        def contender():
            try:
                with team.deployment_lock(private, blocking=False):
                    outcome.append("acquired")
            except BlockingIOError:
                outcome.append("blocked")

        worker = threading.Thread(target=contender)
        worker.start()
        worker.join(timeout=5)
        return "hired"

    monkeypatch.setattr(staff, "hiring", hiring)
    assert staff.run(tmp_path, {"action": "add"}) == "hired"
    assert outcome == ["acquired"]


def test_without_json_the_guest_prints_the_table(tmp_path, paperclip, monkeypatch):  # noqa: F811
    request = guest_request(
        ["campo", "sandbox", "staff", "list", "reference"], monkeypatch
    )
    output = staff.run(tmp_path, request)
    assert output.splitlines()[0].split() == list(COLUMNS)
