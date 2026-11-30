"""Exercise the sandbox's native team configuration without starting services."""

import json
import subprocess
from pathlib import Path

from sandbox import team


def test_default_team_composes_two_isolated_slots(tmp_path):
    source = Path(__file__).resolve().parents[1]
    env = tmp_path / "paperclip.env"
    env.write_text("UNCHANGED=fixture\n")
    overlay = team.compose(
        source, tmp_path, "fixture/hermes:local", tmp_path / "bridge"
    )
    assert (
        team.compose(source, tmp_path, "fixture/hermes:local", tmp_path / "bridge")
        == overlay
    )
    assert env.read_text().count("HERMES_PROFILE_IMAGE=") == 1
    overlay["services"]["server"]["image"] = "fixture/paperclip:local"
    overlay["networks"]["gateways"] = {"external": True}
    composition = tmp_path / "compose.json"
    composition.write_text(json.dumps(overlay))
    result = subprocess.run(  # noqa: S603 -- native Compose receives only a synthetic fixture
        [  # noqa: S607 -- pinned Compose CLI
            "docker-compose",
            "--env-file",
            str(env),
            "-f",
            str(composition),
            "config",
            "--format",
            "json",
        ],
        capture_output=True,
        check=True,
        timeout=20,
    )
    rendered = json.loads(result.stdout)
    services = rendered["services"]
    assert services["server"]["environment"]["CAMPO_FORGEJO_ACCESS_POLICY_FILE"] == (
        "/etc/paperclip/forgejo-agent-access.json"
    )
    stores = set()
    for uid, _, _ in team.SLOTS:
        slot = f"slot-{uid}"
        worker = services[slot]
        dashboard = services[slot + "-dashboard"]
        worker_mounts = {
            mount["target"]: mount["source"] for mount in worker["volumes"]
        }
        dashboard_mounts = {
            mount["target"]: mount["source"] for mount in dashboard["volumes"]
        }
        assert worker["environment"]["HERMES_UID"] == str(uid)
        assert worker["depends_on"].keys() == {slot + "-store", "server"}
        assert "/run/secrets/hermes-admin" not in worker_mounts
        assert "/etc/paperclip" not in worker_mounts
        assert worker_mounts["/opt/data"] == dashboard_mounts["/opt/data"]
        assert worker_mounts["/opt/data"] not in stores
        stores.add(worker_mounts["/opt/data"])


def test_managed_policy_keeps_slots_private_and_admits_reporting_line(tmp_path):
    team.configure(tmp_path, "fixture-company", "fixture-project", 53100, {"model": {}})
    policy = json.loads((tmp_path / "hermes-profile-policy.json").read_text())
    assert policy["allowReportingLineHires"] is True
    assert policy["paperclipApiUrl"] == "http://127.0.0.1:53100"
    assert policy["projectId"] == "fixture-project"
    assert [slot["port"] for slot in policy["slots"]] == [18642, 18643]
    keys = [slot["adminTokenFile"] for slot in policy["slots"]]
    assert len(set(keys)) == 2
