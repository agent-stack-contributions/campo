"""Exercise the deploy warning without Docker or a live inventory."""

import sys
from pathlib import Path

import yaml

TASK = (
    Path(__file__).resolve().parents[1]
    / "components/orchestration/paperclip/deploy/tasks/backup.yml"
)
KEY = "PAPERCLIP_DB_BACKUP_RETENTION_DAYS"


def test_backup_warning_checks_only_active_inputs(tmp_path, hermetic):
    playbook = tmp_path / "check.yml"
    plays = []
    for name, env, overlay in (
        ("stale", f"# {KEY}=2", False),
        ("env", f"{KEY}=private-value", False),
        ("site", "", True),
    ):
        root = tmp_path / name
        (root / "upstream").mkdir(parents=True)
        (root / "upstream/compose.yml").touch()
        (root / "compose.yaml").touch()
        (root / ".env").write_text(env)
        (root / "site.compose.yaml").write_text(
            f"services:\n  server:\n    environment:\n      {KEY}: private-value\n"
        )
        plays.append(
            {
                "hosts": "localhost",
                "gather_facts": False,
                "vars": {
                    "component_root": str(root),
                    "component_spec": {"compose": "compose.yml"},
                    "component_site_overlay": "site.compose.yaml" if overlay else "",
                },
                "tasks": [{"ansible.builtin.include_tasks": str(TASK)}],
            }
        )
    playbook.write_text(yaml.safe_dump(plays))
    result = hermetic.run(
        [
            sys.executable,
            "-m",
            "ansible.cli.playbook",
            "-i",
            "localhost,",
            "-c",
            "local",
            str(playbook),
        ],
        env={"ANSIBLE_PYTHON_INTERPRETER": sys.executable},
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    output = result.stdout + result.stderr
    assert "private-value" not in output
    assert [
        f"WARNING: {KEY}" in part for part in output.split("PLAY [localhost]")[1:]
    ] == [False, True, True]
