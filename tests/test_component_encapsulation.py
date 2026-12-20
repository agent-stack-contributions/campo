"""Verify provider encapsulation in components/ and dispatch from roles/component/."""

import os
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "config/catalog/components.yml"
ROLE_ROOT = ROOT / "deploy/roles/component"


def test_every_catalog_component_maps_to_its_provider_deploy_dir():
    catalog = yaml.safe_load(CATALOG.read_text())["stack_catalog"]
    mapping = yaml.safe_load((ROLE_ROOT / "defaults/main.yml").read_text())[
        "component_provider_dirs"
    ]
    assert set(mapping) == set(catalog)
    for name, rel in mapping.items():
        deploy_dir = ROOT / rel
        assert deploy_dir.is_dir(), f"{name} deploy directory is missing: {deploy_dir}"
        assert rel.startswith("components/")
        assert rel.endswith("/deploy")
        readme = deploy_dir.parent / "README.md"
        assert readme.is_file(), f"{name} provider is missing README.md: {readme}"
        assert readme.read_text().strip(), (
            f"{name} provider has empty README.md: {readme}"
        )


def test_component_role_holds_no_provider_specific_files():
    assert not (ROLE_ROOT / "templates").exists()
    assert not (ROLE_ROOT / "files").exists()
    tasks = sorted(path.name for path in (ROLE_ROOT / "tasks").iterdir())
    assert tasks == ["compose.yml", "main.yml"]


@pytest.mark.parametrize(
    ("name", "expected_files"),
    [
        ("prometheus", ["compose.yaml"]),
        ("mlflow", ["compose.yaml", "Dockerfile"]),
    ],
)
def test_component_role_renders_relocated_templates_and_files(
    tmp_path, hermetic, name, expected_files
):
    stack_root = tmp_path / "stack"
    prom_conf = tmp_path / "prometheus.yml"
    prom_conf.write_text("global:\n  scrape_interval: 15s\n")
    env_file = tmp_path / "mlflow.env"
    env_file.write_text("MLFLOW_TRACKING_USERNAME=synthetic\n")
    auth_file = tmp_path / "mlflow-auth.ini"
    auth_file.write_text("[mlflow]\ndefault_permission = READ\n")
    catalog = yaml.safe_load(CATALOG.read_text())["stack_catalog"]

    value = {
        "mode": "managed",
        "endpoint": "https://service.example.org",
        "config_file": str(prom_conf),
        "port": 5000,
    }
    sensitive = {
        "mlflow": {"env_file": str(env_file), "auth_config_file": str(auth_file)}
    }
    playbook = tmp_path / "render.yml"
    playbook.write_text(
        yaml.safe_dump(
            [
                {
                    "hosts": "localhost",
                    "gather_facts": False,
                    "vars": {
                        "stack_id": "synthetic",
                        "stack_root": str(stack_root),
                        "stack_catalog": catalog,
                        "stack_sensitive": sensitive,
                        "stack_render_only": True,
                        "component": {"key": name, "value": value},
                    },
                    "tasks": [
                        {
                            "ansible.builtin.include_role": {
                                "name": str(ROLE_ROOT),
                            }
                        }
                    ],
                }
            ]
        )
    )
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
        cwd=ROOT,
        env={
            "ANSIBLE_COLLECTIONS_PATH": os.environ.get(
                "ANSIBLE_COLLECTIONS_PATH", str(ROOT / ".ansible/collections")
            ),
            "ANSIBLE_PYTHON_INTERPRETER": sys.executable,
        },
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    for rel in expected_files:
        assert (stack_root / name / rel).is_file()
