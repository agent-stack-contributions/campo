"""Safety and recovery checks for per-profile host folders."""

from __future__ import annotations

import ast
import json
import os
import pwd
import socket
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from control_plane.host import cli, config, render
from control_plane.host import readonly_mounts as mounts
from control_plane.host.delivery_targets import RunOptions
from control_plane.host.zulip import ProfileZulipConfig
from tests.test_host_dynamic_hiring import _container_host
from tests.test_host_practices import _host_with_delivery, _write_yaml


def _host(root: Path, *sources: Path) -> Path:
    raw = _host_with_delivery(root, runtime="container")
    for profile, source in zip(raw["hermes"]["profiles"], sources, strict=False):
        profile["readonly_mounts"] = [{"source": str(source), "target": "/mnt/data"}]
    return _write_yaml(root / "host.yml", raw)


@pytest.mark.parametrize(
    "target",
    [
        "/mnt",
        "/mnt/",
        "/mnt/x/",
        "/mnt/x/y",
        "/mnt/..",
        "/mnt/X",
        "/opt/data",
        "/opt/campo-external-1",
        "/opt/campo-lead-summary",
        "/opt/campo-skills",
        "/opt/board",
        "/opt/agent-plugins",
        "/opt/vendor",
        "/etc",
        "/run/secrets",
    ],
)
def test_invalid_target(target: str) -> None:
    with pytest.raises(ValueError, match="target"):
        mounts.parse_mounts(
            {"readonly_mounts": [{"source": "~/work", "target": target}]},
            "container",
            "profile",
        )


def test_invalid_yaml(tmp_path: Path) -> None:
    raw = _container_host(tmp_path, hiring_cfg={"enabled": False})
    entry = {"source": "~/work", "target": "/mnt/data"}
    profile = raw["hermes"]["profiles"][0]
    bad: Any
    for bad in (
        None,
        {},
        [None],
        [{}],
        [entry, entry],
        [dict(entry, source="relative")],
        [dict(entry, writable=True)],
    ):
        profile["readonly_mounts"] = bad
        with pytest.raises(ValueError, match="readonly_mounts"):
            config.load(_write_yaml(tmp_path / "host.yml", raw))
    raw["hermes"]["runtime"] = "host"
    profile["readonly_mounts"] = []
    with pytest.raises(ValueError, match="runtime: container"):
        config.load(_write_yaml(tmp_path / "host.yml", raw))


def _snapshot(root: Path) -> dict[Path, tuple[int, bytes]]:
    return {
        p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else b"")
        for p in [root, *root.rglob("*")]
        if p.exists()
    }


@pytest.mark.parametrize("existing", [True, False])
def test_refusal_and_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    existing: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    state = tmp_path / "state"
    if existing:
        cli.main(["apply", str(_host(tmp_path)), "--render-only"])
    before = _snapshot(state)
    sources = [tmp_path / "first", tmp_path / "second"]
    path = _host(tmp_path, *sources)
    capsys.readouterr()
    run = Mock(side_effect=AssertionError("unexpected Docker call"))
    monkeypatch.setattr(subprocess, "run", run)
    for flags in ([], ["--render-only"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(["apply", str(path), *flags])
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert all(str(p) in err for p in sources)
        assert "lead:" in err
        assert "reviewer:" in err
        assert before == _snapshot(state)
        run.assert_not_called()
    sources[0].mkdir()
    with pytest.raises(SystemExit) as exc:
        cli.main(["apply", str(path)])
    assert exc.value.code == 2
    assert str(sources[1]) in capsys.readouterr().err
    run.assert_not_called()
    assert before == _snapshot(state)
    monkeypatch.undo()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(mounts, "_docker_root", lambda: tmp_path / "docker")
    sources[1].mkdir()
    cli.main(["apply", str(path), "--render-only"])
    secrets = list(state.rglob("*.env"))
    assert secrets
    assert all(not existing or p.read_bytes() == before[p][1] for p in secrets)
    assert (state / "hermes/compose.yaml").exists()


def test_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _host(tmp_path, tmp_path / "absent", tmp_path / "gone")
    monkeypatch.setattr(cli, "_http_health", lambda *a, **kw: (True, "up"))
    monkeypatch.setattr(cli, "_tcp_open", lambda *a, **kw: True)
    for action in ("plan", "doctor"):
        with pytest.raises(SystemExit) as exc:
            cli.main([action, str(path), "--json"])
        assert exc.value.code == 1
        data = json.loads(capsys.readouterr().out)
        if action == "plan":
            assert data["hermes"]
            assert data["paperclip"]
            rows = data["readonly_mounts"]
        else:
            rows = [r for r in data if r["check"] == "readonly_mounts"]
            assert len(data) > len(rows)
            assert all(r["fix"] for r in rows)
        assert len(rows) == 2
        for row, name, source in zip(
            rows, ("lead", "reviewer"), ("absent", "gone"), strict=True
        ):
            assert not row["ok"]
            assert f"{name}: {tmp_path / source} -> /mnt/data" in row["detail"]
    (tmp_path / "gone").mkdir()
    with pytest.raises(SystemExit):
        cli.main(["plan", str(path)])
    text = capsys.readouterr().out
    assert "absent" in text
    assert "gone" in text
    assert "read-only" in text


def test_maintenance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _host(tmp_path, tmp_path / "absent")
    run = Mock()
    monkeypatch.setattr(cli, "prune_dumps", run)
    cli.main(["prune-dumps", str(path)])
    assert run.call_args.args[0].hermes.profiles[0].readonly_mounts


def test_source_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    work = home / "work"
    work.mkdir(parents=True)
    hidden = home / ".config"
    hidden.mkdir()
    state = tmp_path / "actual"
    state.mkdir()
    (tmp_path / "state").symlink_to(state)
    alias = tmp_path / "alias"
    alias.symlink_to(home)
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "missing")
    cfg = config.load(_host(tmp_path, work))
    for source in (
        home,
        home.parent,
        alias / ".config",
        work / "../.config",
        state,
        loop,
        dangling,
        tmp_path / "host.yml",
        Path("/etc"),
        Path("/"),
    ):
        cfg = config.load(_host(tmp_path, source))
        assert mounts.findings(cfg, runtime=False)[0].error
    mounts._check_path(Path("/etcetera"), cfg)
    cfg = config.load(_host(tmp_path, Path("~/work")))
    monkeypatch.setattr(mounts, "_docker_root", lambda: work / "engine")
    with pytest.raises(ValueError, match="Docker data root"):
        mounts.checked_config(cfg)
    monkeypatch.setattr(mounts, "_docker_root", lambda: tmp_path / "engine")
    assert mounts.checked_config(cfg).hermes.profiles[0].readonly_mounts[
        0
    ].source == str(work)


def test_configured_secrets(tmp_path: Path) -> None:
    # Audit every Path field when adding a host setting, including optional integrations.
    paths: set[str] = set()
    for module in Path(config.__file__).parent.rglob("*.py"):
        for cls in ast.parse(module.read_text()).body:
            if isinstance(cls, ast.ClassDef):
                paths.update(
                    node.target.id
                    for node in cls.body
                    if isinstance(node, ast.AnnAssign)
                    and isinstance(node.target, ast.Name)
                    and "Path" in ast.unparse(node.annotation)
                )
    assert paths == {
        "agent_token_file",
        "ca_file",
        "env_file",
        "git_token_file",
        "model_env_file",
        "moderator_env_file",
        "output_dir",
        "paperclip_env_file",
        "resolved",
        "routing_file",
        "state_dir",
        "task_bridge_dir",
        "token_file",
    }
    work = tmp_path / "work"
    work.mkdir()
    (tmp_path / "delivery.env").symlink_to(work / "token")
    cfg = config.load(_host(tmp_path, work))
    assert "configured secret" in mounts.findings(cfg, runtime=False)[0].error


def test_special_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "tree"
    child = source / "nested"
    child.mkdir(parents=True)
    cfg = config.load(_host(tmp_path, source))
    special = child / "entry"
    with socket.socket(socket.AF_UNIX) as sock:
        with monkeypatch.context() as patch:
            patch.chdir(child)
            sock.bind(special.name)
        with pytest.raises(ValueError, match="socket"):
            mounts.checked_config(cfg)
        assert str(special) in mounts.doctor(cfg)[0].detail
    special.unlink()
    os.mkfifo(special)
    with pytest.raises(ValueError, match="FIFO"):
        mounts.checked_config(cfg)
    special.unlink()
    special.symlink_to("/dev")
    assert not mounts.findings(cfg, runtime=False)[0].error
    with monkeypatch.context() as patch:
        patch.setattr(mounts, "SCAN_LIMIT", 1)
        assert "could not check" in mounts.doctor(cfg)[0].detail
    real_scan = os.scandir

    def scan(path: Path) -> Any:
        if path == child:
            raise PermissionError(path)
        return real_scan(path)

    monkeypatch.setattr(os, "scandir", scan)
    assert "could not check" in mounts.doctor(cfg)[0].detail
    monkeypatch.setattr(mounts, "_mountpoints", lambda: [child, source / "other"])
    with pytest.raises(ValueError, match=r"nested.*other"):
        mounts.checked_config(cfg)


def test_isolation(tmp_path: Path) -> None:
    source = tmp_path / "$work: folder"
    source.mkdir()
    cfg = config.load(_host(tmp_path, source))
    services = render.hermes_container_compose(cfg, render.pinned_images(), tmp_path)[
        "services"
    ]
    assert str(source) not in str(services["hermes-reviewer"])
    assert services["hermes-lead"]["volumes"][-1] == {
        "type": "bind",
        "source": str(tmp_path / "$$work: folder"),
        "target": "/mnt/data",
        "read_only": True,
        "bind": {
            "recursive": "readonly",
            "propagation": "rprivate",
            "create_host_path": False,
        },
    }
    raw = _container_host(tmp_path)

    def hires() -> bytes:
        loaded = config.load(_write_yaml(tmp_path / "host.yml", raw))
        return Path(
            render.render_all(loaded, systemd_dir=tmp_path / "units")["hire_compose"]
        ).read_bytes()

    initial = hires()
    raw["hermes"]["profiles"][0]["readonly_mounts"] = [
        {"source": str(source), "target": "/mnt/data"}
    ]
    assert initial == hires()


def test_nested_secrets(tmp_path: Path) -> None:
    cfg = config.load(_host(tmp_path))
    p = cfg.hermes.profiles[0]
    files = [tmp_path / str(i) for i in range(12)]
    profile = replace(
        p,
        env_file=files[0],
        zulip=ProfileZulipConfig(email="bot@example.org", env_file=files[1]),
    )
    disc = replace(
        cfg.zulip.discussions, moderator_env_file=files[2], paperclip_env_file=files[3]
    )
    cfg = replace(
        cfg,
        hermes=replace(cfg.hermes, profiles=(profile,)),
        zulip=replace(cfg.zulip, discussions=disc),
        git_provider=replace(
            cfg.git_provider,
            token_file=files[4],
            agent_token_file=files[10],
            ca_file=files[11],
        ),
        scorecard=replace(cfg.scorecard, env_file=files[5]),
        delivery=replace(cfg.delivery, env_file=files[6]),
        hiring=replace(cfg.hiring, model_env_file=files[7]),
        feedback=replace(cfg.feedback, token_file=files[8]),
    )
    # Multi-target delivery uses the shared provider token, not per-target YAML.
    opts = RunOptions("github", "", "co", git_token_file=files[9])
    assert set(mounts.secret_files([cfg, opts])) == set(files)


@pytest.mark.parametrize(
    ("engine", "kernel", "change", "problem"),
    [
        ("24.0", "6.1", {}, "Engine"),
        ("25.0", "5.11", {}, "Linux"),
        ("25.0", "5.12", {"recursive": "enabled"}, "Compose"),
        ("25.0", "5.12", {"propagation": "shared"}, "Compose"),
        ("25.0", "5.12", {"create_host_path": True}, "Compose"),
        ("25.0", "5.12", {"read_only": False}, "Compose"),
        ("25.0", "5.12", {}, ""),
    ],
)
def test_capability_gate(  # noqa: PLR0913 -- capability matrix
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    engine: str,
    kernel: str,
    change: dict[str, Any],
    problem: str,
) -> None:
    work = tmp_path / "work"
    work.mkdir()

    def docker(command: str, *_args: str, document: str | None = None) -> Any:
        if command == "info":
            return {
                "ServerVersion": engine,
                "KernelVersion": kernel,
                "DockerRootDir": str(tmp_path / "docker"),
            }
        assert document
        parsed = json.loads(document)
        volume = parsed["services"]["probe"]["volumes"][0]
        if "read_only" in change:
            volume.update(change)
        else:
            volume["bind"].update(change)
        return parsed

    monkeypatch.setattr(mounts, "_docker", docker)
    cfg = config.load(_host(tmp_path, work))
    if problem:
        with pytest.raises(ValueError, match=problem):
            mounts.checked_config(cfg)
    else:
        assert mounts.checked_config(cfg) == cfg


def test_system_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = config.load(_host(tmp_path))
    monkeypatch.setattr(pwd, "getpwall", lambda: [])
    monkeypatch.setenv("HOME", str(tmp_path))
    for root in ("/tmp", "/var/tmp"):  # noqa: S108 -- denied roots
        with pytest.raises(ValueError, match="dedicated subdirectory"):
            mounts._check_path(Path(root).resolve(), cfg)
    for root in ("/boot", "/var/lib/docker", "/var/lib/containers", "/root"):
        with pytest.raises(ValueError, match="protected directory"):
            mounts._check_path(Path(root).resolve() / "work", cfg)
    monkeypatch.setenv("HOME", "/root")
    mounts._check_path(Path("/root").resolve() / "work", cfg)
    with pytest.raises(ValueError, match="hidden home"):
        mounts._check_path(Path("/root").resolve() / ".ssh", cfg)


def test_other_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = config.load(_host(tmp_path))
    home = tmp_path / "other" / "www"
    monkeypatch.setattr(pwd, "getpwall", lambda: [Mock(pw_dir=str(home))])
    for path in (home, home.parent, home / ".config" / "file"):
        with pytest.raises(ValueError, match="would expose a home"):
            mounts._check_path(path, cfg)


def test_device_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "entry").touch()
    original = Path.stat

    def stat(path: Path, **kwargs: Any) -> Any:
        if path == tmp_path:
            return Mock(st_dev=-1)
        return original(path, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    with pytest.raises(ValueError, match=r"submount: .*entry"):
        mounts._scan(tmp_path)


def test_docker_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work = tmp_path / "work"
    work.mkdir()
    cfg = config.load(_host(tmp_path, work))
    failure = subprocess.CompletedProcess(["docker", "info"], 1, "", "daemon offline")
    monkeypatch.setattr(subprocess, "run", Mock(return_value=failure))
    with pytest.raises(ValueError, match="daemon offline"):
        mounts.checked_config(cfg)
