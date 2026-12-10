"""Actual Grafana version upgrade and native SQLite restore, synthetic data only."""

import hashlib
import json
import os
import secrets
from functools import partial
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

from .grafana_fixture import (
    BEFORE,
    backup_database,
    command,
    compose_fixture,
    grafana_api,
    play_fixture,
    restore,
    save_inventory,
    wait_for_grafana,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_RELEASE_RECOVERY") != "1",
    reason="requires the disposable native Docker host from release CI",
)
ROOT = Path(__file__).resolve().parents[1]


def check_restored_application(restore_volume, backup, env, api, ready):
    scratch = "restore-check-" + uuid4().hex[:8]
    try:
        restore(restore_volume, backup)
        # The restored copy must boot the real application and return its data.
        command(
            "docker",
            "run",
            "-d",
            "--name",
            scratch,
            "--init",
            "--publish",
            "127.0.0.1:13304:3000",
            "--env-file",
            str(env),
            "--mount",
            "type=volume,src=" + restore_volume + ",dst=/var/lib/grafana",
            BEFORE,
        )
        assert ready(13304)["version"] == "12.2.0"
        assert api(port=13304)["dashboard"]["title"] == "Synthetic recovery fixture"
        command("docker", "rm", "--force", scratch)
    finally:
        command("docker", "rm", "--force", scratch, check=False)


def recovery_inventory(tmp_path, identity, password):
    env = tmp_path / "grafana.env"
    env.write_text(
        "GF_SECURITY_ADMIN_USER=owner\nGF_SECURITY_ADMIN_PASSWORD=" + password + "\n"
    )
    env.chmod(0o600)
    current = yaml.safe_load((ROOT / "config/catalog/components.yml").read_text())[
        "stack_catalog"
    ]["grafana"]["image"]
    assert current != BEFORE
    variables = {
        "ansible_connection": "local",
        "stack_id": identity,
        "stack_root": str(tmp_path / "state"),
        "stack_sensitive": {"grafana": {"env_file": str(env)}},
        "stack_components": {
            "grafana": {
                "mode": "managed",
                "installation": "new",
                "endpoint": "http://127.0.0.1:13303",
                "port": 13303,
                "health_url": "http://127.0.0.1:13303/api/health",
            }
        },
    }
    inventory = tmp_path / "hosts.yml"

    return env, variables, inventory, current


def test_native_version_upgrade_and_restored_rollback(tmp_path):
    identity = "release-recovery-" + uuid4().hex[:8]
    password = secrets.token_hex(24)
    env, variables, inventory, current = recovery_inventory(
        tmp_path, identity, password
    )
    state = tmp_path / "state" / "grafana"
    volume = identity + "-grafana_data"
    restore_volume = identity + "-restore"
    save = partial(save_inventory, inventory, variables)

    play = partial(play_fixture, inventory)

    compose = partial(compose_fixture, state, identity)

    api = partial(grafana_api, password)

    ready = partial(wait_for_grafana, api)

    save()
    try:
        play("deploy", old=True)
        before = ready(13303)["version"]
        assert before == "12.2.0"
        uid = "restore-" + uuid4().hex[:8]
        api(
            "/api/dashboards/db",
            body={
                "dashboard": {
                    "id": None,
                    "uid": uid,
                    "title": "Synthetic recovery fixture",
                    "schemaVersion": 40,
                    "panels": [],
                },
                "overwrite": False,
            },
        )
        denied = play("upgrade", check=False)
        assert denied.returncode != 0
        assert b"Check backup attestation" in denied.stdout
        assert api("/api/health")["version"] == before
        compose("stop")
        backup = backup_database(volume)
        assert backup.startswith(b"SQLite format 3")
        backup_hash = hashlib.sha256(backup).hexdigest()
        restored_dashboard = partial(api, "/api/dashboards/uid/" + uid)
        check_restored_application(
            restore_volume, backup, env, restored_dashboard, ready
        )
        variables["stack_backup_receipt"] = {
            "verified": True,
            "restore_tested": True,
            "id": "sha256:" + backup_hash,
        }
        save()
        play("upgrade")
        after = ready(13303)["version"]
        assert after != before
        assert api("/api/dashboards/uid/" + uid)["dashboard"]["uid"] == uid
        # Restore old data before selecting old software. Never downgrade a migrated DB.
        compose("down")
        restore(volume, backup)
        variables["stack_restore_receipt"] = {
            "native_restore_complete": True,
            "id": "sha256:" + backup_hash,
        }
        save()
        play("recover", old=True)
        assert ready(13303)["version"] == before
        assert api("/api/dashboards/uid/" + uid)["dashboard"]["uid"] == uid
        print(
            json.dumps(
                {
                    "component": "grafana",
                    "before_image": BEFORE,
                    "target_image": current,
                    "before_version": before,
                    "target_version": after,
                    "backup_sha256": backup_hash,
                    "native_restore_application_readback": True,
                    "backup_missing_denied": True,
                    "upgrade_preserved_dashboard": True,
                    "restore_before_downgrade": True,
                    "restored_dashboard_uid": uid,
                    "limit": "This proves Grafana only; it does not qualify Paperclip/Zulip/Hermes data recovery.",
                }
            )
        )
    finally:
        if (state / "compose.yaml").exists():
            compose("down", "--volumes")
        command("docker", "volume", "rm", restore_volume, check=False)
