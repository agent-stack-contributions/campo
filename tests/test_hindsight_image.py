"""Lock the offline build and disposable gateway profile to the Ansible recipe."""

import hashlib
import json
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest
import yaml
from jinja2 import StrictUndefined, Template

from control_plane.host import hindsight_gate as gate
from control_plane.host import hindsight_image as image


def test_recipe_parity():
    tasks = image.RECIPE / "tasks"
    roles = (tasks / "hermes-memory.yml").read_text()
    for rule in (gate.URL, gate.BANK, gate.KEY):
        assert rule in roles
    recipe = yaml.safe_load((tasks / "hermes-memory-profile.yml").read_text())
    copies = {
        step["ansible.builtin.copy"]["dest"]: step["ansible.builtin.copy"]["content"]
        for step in recipe[1]["block"]
        if "ansible.builtin.copy" in step
    }
    template = Template(
        copies["{{ memory_home }}/hindsight/config.json"].replace(
            "to_nice_json", "tojson"
        ),
        undefined=StrictUndefined,
    )
    expected = template.render(
        memory_role={
            "hindsight": {"api_url": "https://memory.test", "bank_id": "gate"}
        },
        component_memory_keys=["key"],
        memory_role_index=0,
    )
    assert json.loads(expected) == dict(
        gate.SETTINGS, api_url="https://memory.test", bank_id="gate", api_key="key"
    )
    assert image.PINS["hermes_provider_version"] == "2.0.0"
    assert image.PINS["version"] == "1.1.0"
    rendered = image.dockerfile("local:test")
    assert rendered.startswith("FROM local:test\n")
    assert "hermes-memory-ui" not in rendered
    assert "COPY tool-cache/" in rendered
    for wheel, digest in image.WHEELS.items():
        name, version, *_ = wheel.split("-")
        assert wheel in rendered
        assert wheel in roles
        package = name.replace("_", "-")
        assert f"{package}=={version} --hash=sha256:{digest}" in rendered


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    repo = tmp_path / "checkout"
    source = repo / image.SOURCE
    source.mkdir(parents=True)
    (source / "plugin.yaml").write_text("name: hindsight\nversion: 2.0.0\n")
    (source / "__init__.py").touch()
    (source / "nested").mkdir()
    (source / "nested/__init__.py").touch()
    (repo / ".gitignore").write_text("*.private\n")

    def git(*args):
        return subprocess.check_output(  # noqa: S603
            ["git", "-C", str(repo), *args],  # noqa: S607
            text=True,
        ).strip()

    git("init", "-q")
    git("add", ".")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.test",
        "commit",
        "-qm",
        "fixture",
    )
    monkeypatch.setitem(image.PINS, "extension_revision", git("rev-parse", "HEAD"))
    return repo


@pytest.mark.parametrize("mask", [0o022, 0o077])
def test_stage_only_pinned_files(checkout, tmp_path, monkeypatch, mask):
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "secret").touch()
    (checkout / "secret").touch()
    for name in image.WHEELS:
        (wheels / name).write_bytes(b"fixture")
        monkeypatch.setitem(image.WHEELS, name, hashlib.sha256(b"fixture").hexdigest())
    archive = (
        tmp_path / ("fetch-" + hashlib.sha256(b"archive").hexdigest()) / "pnpm.tgz"
    )
    archive.parent.mkdir()
    archive.write_bytes(b"archive")
    (archive.parent / "secret").touch()
    dest = tmp_path / "context"
    previous = os.umask(mask)
    try:
        image.stage_inputs(dest, checkout, wheels, [archive])
    finally:
        os.umask(previous)
    for directory in (
        "hindsight",
        "hindsight/nested",
        "tool-cache",
        f"tool-cache/{archive.parent.name}",
    ):
        assert stat.S_IMODE((dest / directory).stat().st_mode) == 0o755
    for file_path in (
        *image.WHEELS,
        f"tool-cache/{archive.parent.name}/pnpm.tgz",
    ):
        assert stat.S_IMODE((dest / file_path).stat().st_mode) == 0o644
    assert {str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file()} == {
        *image.WHEELS,
        "hindsight/plugin.yaml",
        "hindsight/__init__.py",
        "hindsight/nested/__init__.py",
        f"tool-cache/{archive.parent.name}/pnpm.tgz",
    }


@pytest.mark.parametrize("problem", ["missing", "corrupt", "symlink"])
def test_refuse_bad_wheel(checkout, tmp_path, problem):
    wheel = tmp_path / next(iter(image.WHEELS))
    if problem == "corrupt":
        wheel.write_bytes(b"wrong")
    elif problem == "symlink":
        wheel.symlink_to(checkout / ".gitignore")
    with pytest.raises(ValueError, match=r"regular file|Wrong hash"):
        image.stage_inputs(tmp_path / "context", checkout, tmp_path, [])


@pytest.mark.parametrize("problem", ["revision", "ignored", "dirty", "version"])
def test_refuse_bad_source(checkout, tmp_path, monkeypatch, problem):
    source = checkout / image.SOURCE
    if problem == "revision":
        monkeypatch.setitem(image.PINS, "extension_revision", "0" * 40)
    elif problem == "ignored":
        (source / "key.private").touch()
    elif problem == "dirty":
        (source / "plugin.yaml").write_text("dirty")
    else:
        monkeypatch.setitem(image.PINS, "hermes_provider_version", "different")
    with pytest.raises(ValueError, match=r"catalog|clean|version"):
        image.stage_provider(checkout, tmp_path / "context")


def test_gate_profile(tmp_path):
    key = tmp_path / "key"
    key.write_text("a" * 64)
    key.chmod(0o600)
    gate.profile(tmp_path, "https://memory.test", "gate", key)
    settings = tmp_path / "hindsight/config.json"
    assert stat.S_IMODE(settings.stat().st_mode) == 0o600
    assert json.loads(settings.read_text())["api_key"] == key.read_text()
    assert (tmp_path / "plugins/hindsight").readlink() == Path(
        "/opt/agent-plugins/hindsight"
    )
    config = (tmp_path / "config.yaml").read_text()
    assert key.read_text() not in config
    assert yaml.safe_load(config)["memory"]["provider"] == "hindsight"
    compile(gate.PROBE, "probe", "exec")


def test_refuse_bad_gate_inputs(tmp_path):
    key = tmp_path / "key"
    key.write_text("invalid")
    key.chmod(0o644)
    with pytest.raises(ValueError, match=r"0600"):
        gate.profile(tmp_path, "https://memory.test", "gate", key)
    key.chmod(0o600)
    with pytest.raises(ValueError, match=r"key format"):
        gate.profile(tmp_path, "https://memory.test", "gate", key)
    with pytest.raises(ValueError, match=r"HTTPS"):
        gate.profile(tmp_path, "http://memory.test", "gate", key)
    with pytest.raises(ValueError, match=r"bank name"):
        gate.profile(tmp_path, "https://memory.test", "Bad_Bank", key)
    with pytest.raises(ValueError, match=r"private 0600"):
        gate.profile(tmp_path, "https://memory.test", "gate", Path("relative/key"))
    link = tmp_path / "key-link"
    link.symlink_to(key)
    with pytest.raises(ValueError, match=r"private 0600"):
        gate.profile(tmp_path, "https://memory.test", "gate", link)


def test_variant_tag_and_digest_prefix_validation():
    assert re.fullmatch(
        r"campo/hermes-hindsight:[0-9a-f]{12}-[0-9a-f]{12}", image.VARIANT
    )
    assert image._digest_prefix("sha256:" + "a" * 64) == "a" * 12  # pylint: disable=protected-access
    for bad in ("latest", "sha256:short", "md5:" + "a" * 64):
        with pytest.raises(ValueError, match="sha256:<64 hex>"):
            image._digest_prefix(bad)  # pylint: disable=protected-access


def test_refuse_bad_pnpm_archive(checkout, tmp_path, monkeypatch):
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    for name in image.WHEELS:
        (wheels / name).write_bytes(b"fixture")
        monkeypatch.setitem(image.WHEELS, name, hashlib.sha256(b"fixture").hexdigest())
    bad_dir = tmp_path / "not-a-fetch-dir"
    bad_dir.mkdir()
    bad_archive = bad_dir / "pnpm.tgz"
    bad_archive.write_bytes(b"archive")
    with pytest.raises(ValueError, match=r"fetch-<sha256>"):
        image.stage_inputs(tmp_path / "ctx1", checkout, wheels, [bad_archive])

    real_dir = tmp_path / ("fetch-" + hashlib.sha256(b"archive").hexdigest())
    real_dir.mkdir()
    (real_dir / "pnpm.tgz").write_bytes(b"archive")
    sym_parent = tmp_path / "sym-parent"
    sym_parent.mkdir()
    alias = sym_parent / real_dir.name
    alias.symlink_to(real_dir)
    with pytest.raises(ValueError, match=r"fetch-<sha256>"):
        image.stage_inputs(tmp_path / "ctx2", checkout, wheels, [alias / "pnpm.tgz"])


def test_build_tags_and_cleans_up_on_failure(tmp_path, monkeypatch):
    calls: list[tuple[str, ...]] = []

    def fake_docker(*args):
        calls.append(args)
        if args[0] == "build":
            raise subprocess.CalledProcessError(1, ["docker", *args])

    monkeypatch.setattr(image, "docker", fake_docker)
    with pytest.raises(subprocess.CalledProcessError):
        image.build(tmp_path)
    assert calls[0][0:2] == ("image", "tag")
    assert calls[1][0:3] == ("build", "--pull=false", "--network=none")
    assert calls[2][0:2] == ("image", "rm")
    assert calls[2][2] == calls[0][3]
    assert (tmp_path / "Dockerfile").is_file()


def test_checked_image_validates_base_layers(monkeypatch):
    good = json.dumps(
        [
            {"RootFS": {"Layers": ["sha256:1"]}},
            {"Id": "sha256:variant", "RootFS": {"Layers": ["sha256:1", "sha256:2"]}},
        ]
    )
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **k: good)
    assert gate.checked_image() == "sha256:variant"

    bad = json.dumps(
        [
            {"RootFS": {"Layers": ["sha256:1"]}},
            {"Id": "sha256:other", "RootFS": {"Layers": ["sha256:x", "sha256:2"]}},
        ]
    )
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **k: bad)
    with pytest.raises(ValueError, match="pinned managed Hermes"):
        gate.checked_image()


def test_gate_run_refuses_root_and_cleans_up(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "getuid", lambda: 0)
    monkeypatch.setattr(os, "getgid", lambda: 0)
    with pytest.raises(ValueError, match="non-root"):
        gate.run(tmp_path)

    monkeypatch.setattr(os, "getuid", lambda: 1000)
    monkeypatch.setattr(os, "getgid", lambda: 1000)
    monkeypatch.setattr(gate, "checked_image", lambda: "sha256:variant")
    captured: dict[str, object] = {}

    def fake_check_output(cmd, env=None, text=False):
        _ = text
        captured["cmd"] = cmd
        captured["env"] = env
        return "cid-123\n"

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        _ = kwargs
        calls.append(cmd)
        code = 0 if "curl" in cmd else 1
        return subprocess.CompletedProcess(cmd, code)

    monkeypatch.setattr(subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(SystemExit, match="Provider discovery"):
        gate.run(tmp_path)
    run_cmd = captured["cmd"]
    run_env = captured["env"]
    assert isinstance(run_cmd, list)
    assert isinstance(run_env, dict)
    assert "API_SERVER_KEY" in run_env
    assert run_env["API_SERVER_KEY"] not in " ".join(run_cmd)
    assert "--log-driver=none" in run_cmd
    assert calls[-1] == ["docker", "rm", "-fv", "cid-123"]
