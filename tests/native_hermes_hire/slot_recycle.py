"""Retire one identity and hire another on the same managed slot."""

import argparse
import json
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from .check import PYTHON, Fixture, auth
from .transport import docker

CHECK_STORE = """
import json
import sys
from pathlib import Path

old, new = sys.argv[1:]
home = Path('/opt/data')
assert (home / 'profiles' / new / '.env').is_file()
for path in (
    home / 'profiles' / old / '.env',
    home / 'previous-identity-fixture',
    Path('/var/lib/hermes-slot/retired') / old / 'profiles' / old / '.env',
):
    try:
        with path.open('rb') as file:
            file.read(1)
    except FileNotFoundError:
        continue
    raise AssertionError(f'New worker can open previous store file: {path}')
print(json.dumps({'old_credential_unreadable': True, 'old_root_state_absent': True}))
"""


def run(fixture):
    fixture.start()
    project = fixture.enroll()
    manager = fixture.manager()
    fixture.leave_retired_binding()
    first, previous_profile = fixture.hire(manager, "agents")
    first_row = fixture.board.expect(f"/api/agents/{first}")
    first_key = fixture.key(previous_profile, "API_SERVER_KEY")
    docker(
        "exec",
        "-u",
        "11001:11001",
        fixture.worker,
        "touch",
        "/opt/data/previous-identity-fixture",
    )
    fixture.report(first, project)
    fixture.retire(first, previous_profile)
    second, profile = fixture.hire(manager, "agent-hires")
    second_row = fixture.board.expect(f"/api/agents/{second}")
    port = urlparse(first_row["adapterConfig"]["apiBaseUrl"]).port
    assert port == urlparse(second_row["adapterConfig"]["apiBaseUrl"]).port == 18642
    assert docker(*fixture.compose, "ps", "-q", "hermes") == fixture.worker
    result = docker(
        "exec",
        "-u",
        "11001:11001",
        fixture.worker,
        PYTHON,
        "-c",
        CHECK_STORE,
        previous_profile,
        profile,
    )
    assert (
        fixture.gateway.call(f"/p/{profile}/health/detailed", headers=auth(first_key))[
            0
        ]
        == 401
    )
    fixture.check_retired_memory(previous_profile)
    print(
        json.dumps({"same_port": port, "same_worker": True, **json.loads(result)}),
        flush=True,
    )
    fixture.report(second, project)
    fixture.retire(second, profile)
    fixture.check_retired_memory(profile)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paperclip-image", required=True)
    parser.add_argument("--hermes-image", required=True)
    parser.add_argument("--task-bridge", required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="managed-slot-recycle-") as directory:
        fixture = Fixture(Path(directory), args)
        try:
            run(fixture)
        finally:
            docker(*fixture.compose, "down", "-v")


if __name__ == "__main__":
    main()
