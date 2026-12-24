"""The project check on a TypeScript repository: the lock guard and `npm ci` offline.

These tests use the real npm and no network. A small local registry serves one package
to `npm cache add`, the same command the workflow's network lane runs.
"""

import base64
import hashlib
import http.server
import io
import json
import re
import shutil
import subprocess
import sys
import tarfile
import threading
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from tests.test_check_project import _git, check

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / "examples/project/.forgejo/workflows/check.yml"
FIXTURE = ROOT / "tests/fixtures/typescript-project"
REGISTRY = "https://registry.npmjs.org"
HASH = "sha512-" + "A" * 86 + "=="
needs_npm = pytest.mark.skipif(shutil.which("npm") is None, reason="npm is missing")


def source_script() -> str:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    return cast("str", workflow["jobs"]["source"]["steps"][0]["run"])


def run_guard(tmp_path: Path, lock: str) -> subprocess.CompletedProcess[str]:
    match = re.search(r"<<'NPM_LOCK_PY'\n(.*?)\nNPM_LOCK_PY\n", source_script(), re.S)
    assert match, "the source job downloads npm packages without a lock guard"
    path = tmp_path / "lock"
    path.write_text(lock)
    return subprocess.run(  # noqa: S603 -- fixed interpreter, synthetic lock text
        [sys.executable, "-I", "-", str(path)],
        input=match.group(1),
        text=True,
        capture_output=True,
        check=False,
    )


def entry(package: str = "demo", **extra: Any) -> dict[str, Any]:
    base = package.rpartition("/")[2]
    return {
        "version": "1.0.0",
        "resolved": f"{REGISTRY}/{package}/-/{base}-1.0.0.tgz",
        "integrity": HASH,
    } | extra


def lock_text(packages: dict[str, Any], version: int = 3) -> str:
    return json.dumps({"lockfileVersion": version, "packages": {"": {}} | packages})


def test_the_guard_accepts_the_generated_fixture_lock(tmp_path):
    result = run_guard(tmp_path, (FIXTURE / "package-lock.json").read_text())
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == [
        "@types/node@24.10.1",
        "typescript@5.9.3",
        "undici-types@7.16.0",
    ]


def test_the_guard_lists_each_package_this_runner_needs_once(tmp_path):
    no_address = entry("no-address")
    del no_address["resolved"]
    packages = {
        "node_modules/demo": entry(),
        "node_modules/a/node_modules/demo": entry(),
        "node_modules/no-address": no_address,
        "node_modules/alias": entry("@scope/real", name="@scope/real"),
        "node_modules/a/node_modules/bundled": {"version": "1.0.0", "inBundle": True},
        "node_modules/ours": entry("ours", optional=True, os=["linux"], cpu=["x64"]),
        "node_modules/mac": entry("mac", optional=True, os=["darwin"]),
        "node_modules/musl": entry("musl", optional=True, libc=["musl"]),
        "node_modules/not-win": entry("not-win", optional=True, os=["!win32"]),
        "node_modules/web": {"resolved": "packages/web", "link": True},
        "packages/web": {"version": "1.0.0"},
    }
    result = run_guard(tmp_path, lock_text(packages))
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == [
        "@scope/real@1.0.0",
        "demo@1.0.0",
        "no-address@1.0.0",
        "not-win@1.0.0",
        "ours@1.0.0",
    ]


@pytest.mark.parametrize(
    "package",
    [
        entry(resolved="git+ssh://git@example.invalid/demo.git#" + "a" * 40),
        entry(resolved="https://example.invalid/demo-1.0.0.tgz"),
        entry(resolved="http://registry.npmjs.org/demo/-/demo-1.0.0.tgz"),
        entry(resolved="file:demo-1.0.0.tgz"),
        # A registry address of another package than the lock names.
        entry(resolved=f"{REGISTRY}/evil/-/evil-1.0.0.tgz"),
        entry(integrity=None),
        entry(integrity="sha1-" + "A" * 27 + "="),
        entry(integrity=f"{HASH} sha1-" + "A" * 27 + "="),
        entry(version="git+https://example.invalid/demo.git", resolved=None),
        entry(version="1.0.0 --registry=https://example.invalid", resolved=None),
        entry(name="--registry", resolved=None),
        entry(name="../demo", resolved=None),
        {"resolved": "../outside", "link": True},
        {"resolved": "packages/missing", "link": True},
        "demo",
    ],
)
def test_the_guard_refuses_what_is_not_a_hashed_registry_package(tmp_path, package):
    result = run_guard(tmp_path, lock_text({"node_modules/demo": package}))
    assert result.returncode != 0
    assert "refusing 'node_modules/demo'" in result.stderr
    assert not result.stdout


@pytest.mark.parametrize(
    "lock",
    ["", "{", "[]", "{}", lock_text({}, version=1), '{"lockfileVersion":3}'],
)
def test_the_guard_refuses_a_file_that_is_no_current_npm_lock(tmp_path, lock):
    result = run_guard(tmp_path, lock)
    assert result.returncode != 0
    assert not result.stdout


def test_the_guard_refuses_a_project_folder_outside_the_repository(tmp_path):
    for key in ("../outside", "/etc"):
        result = run_guard(tmp_path, lock_text({key: {"version": "1.0.0"}}))
        assert "outside the repository" in result.stderr


def test_the_network_lane_drops_the_token_before_any_download():
    source = source_script()
    unset = source.index("unset READ_TOKEN")
    assert unset < source.index("npm cache add")
    assert unset < source.index("pip download")
    # npm gets names from the guard and never the project's own files.
    assert '< "$CACHE/npm-packages"' in source
    assert "package.json" not in re.sub(r"#.*", "", source)


def tarball(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, text in files.items():
            info = tarfile.TarInfo(f"package/{name}")
            info.size, info.mode = len(text), 0o755
            archive.addfile(info, io.BytesIO(text.encode()))
    return buffer.getvalue()


@pytest.fixture(scope="module")
def staged(tmp_path_factory):
    """An npm cache filled from a local registry, and the package's real hash."""
    manifest = {
        "name": "demo",
        "version": "1.0.0",
        "bin": {"demo-check": "cli.js", "node": "cli.js"},
        "scripts": {"install": "touch install-script-ran"},
    }
    data = tarball(
        {
            "package.json": json.dumps(manifest),
            "index.js": "module.exports = 42;\n",
            "cli.js": "#!/usr/bin/env node\nprocess.exit(require('./index.js') - 42);\n",
        }
    )
    digest = "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()

    class Registry(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = data
            if not self.path.endswith(".tgz"):
                origin = f"http://{self.headers['Host']}"
                dist = {"tarball": f"{origin}/demo-1.0.0.tgz", "integrity": digest}
                versions = {"1.0.0": manifest | {"dist": dist}}
                document = {
                    "name": "demo",
                    "dist-tags": {"latest": "1.0.0"},
                    "versions": versions,
                }
                body = json.dumps(document).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Registry)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    folder = tmp_path_factory.mktemp("npm")
    npm = shutil.which("npm")
    assert npm
    # The fixed prefix the check image has, pointing at this machine's Node.js.
    installed = folder / "prefix/mise/installs/node/test"
    installed.mkdir(parents=True)
    (installed / "bin").symlink_to(Path(npm).parent)
    try:
        subprocess.run(  # noqa: S603 -- npm from PATH against the local registry
            [
                npm,
                "cache",
                "add",
                "--ignore-scripts",
                "--update-notifier=false",
                f"--cache={folder / 'cache'}",
                f"--registry=http://127.0.0.1:{server.server_port}",
                "demo@1.0.0",
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )
    finally:
        server.shutdown()
        server.server_close()
    return folder, digest


def run_project(
    tmp_path: Path,
    staged: tuple[Path, str],
    command: str,
    *,
    lock: str = "package-lock.json",
    files: dict[str, str] | None = None,
    **changes: Any,
) -> tuple[int, dict[str, Any]]:
    cache, digest = staged
    repo = tmp_path / "project"
    root = (repo / lock).parent
    root.mkdir(parents=True)
    tools = {"demo-check": "cli.js", "node": "cli.js"}
    package = entry(integrity=digest, hasInstallScript=True, bin=tools) | changes
    wanted = {"dependencies": {"demo": "1.0.0"}}
    packages = {
        "": wanted,
        "node_modules/demo": {k: v for k, v in package.items() if v is not None},
    }
    (root / "package.json").write_text(json.dumps(wanted))
    (repo / lock).write_text(lock_text(packages))
    for name, text in (files or {}).items():
        (root / name).write_text(text)
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.test")
    _git(repo, *identity, "commit", "-qm", "initial")
    report = tmp_path / "report.json"
    code = check.main(
        [
            "--prefix",
            str(cache / "prefix"),
            "project",
            "HEAD",
            "--source",
            str(repo),
            "--command",
            command,
            "--lock",
            lock,
            "--npm-cache",
            str(cache / "cache"),
            "--output",
            str(report),
        ]
    )
    return code, json.loads(report.read_text()) if report.exists() else {}


@needs_npm
@pytest.mark.parametrize("resolved", [f"{REGISTRY}/demo/-/demo-1.0.0.tgz", None])
def test_a_locked_package_installs_offline_and_its_tool_runs(
    tmp_path, staged, resolved
):
    """Campo's sandboxes write locks without `resolved`; both kinds must install."""
    # `demo` also ships a `node` tool, which must not replace the pinned Node.js.
    command = (
        "demo-check && node -e 'if (require(\"demo\") !== 42) process.exit(1)'"
        " && test ! -e node_modules/demo/install-script-ran"
        " && git diff --exit-code"
    )
    code, report = run_project(tmp_path, staged, command, resolved=resolved)
    assert code == 0, report
    assert report["results"] == {"check": "pass", "install": "pass"}
    assert report["mode"] == "project"
    assert report["tree"] != "absent"


@needs_npm
def test_a_lock_in_a_subfolder_installs_there(tmp_path, staged):
    code, report = run_project(
        tmp_path, staged, "demo-check", lock="web/package-lock.json"
    )
    assert code == 0, report


@needs_npm
def test_a_failing_command_is_red(tmp_path, staged):
    code, report = run_project(tmp_path, staged, "node -e 'process.exit(1)'")
    assert code == 1
    assert report["unlisted_failures"] == ["check"]


@needs_npm
@pytest.mark.parametrize(
    "case",
    [
        {"integrity": HASH},
        {"files": {"package.json": '{"dependencies":{"other":"1.0.0"}}'}},
        {"files": {"package-lock.json": "{"}},
    ],
)
def test_a_lock_that_does_not_match_is_red_before_the_command_runs(
    tmp_path, staged, case
):
    code, report = run_project(tmp_path, staged, "true", **case)
    assert code == 1
    assert report["results"] == {"install": "fail"}


@needs_npm
def test_the_project_cannot_turn_install_scripts_or_the_network_on(tmp_path, staged):
    npmrc = {".npmrc": "ignore-scripts=false\noffline=false\n"}
    command = "test ! -e node_modules/demo/install-script-ran"
    code, report = run_project(tmp_path, staged, command, files=npmrc)
    assert code == 0, report


@needs_npm
def test_the_command_can_run_one_package_install_script(tmp_path, staged):
    """The way the project README gives for a package that needs its script."""
    command = "npm rebuild demo && test -e node_modules/demo/install-script-ran"
    code, report = run_project(tmp_path, staged, command)
    assert code == 0, report


@needs_npm
def test_a_second_npm_lock_that_npm_would_prefer_exits_3(tmp_path, staged, capsys):
    extra = {"npm-shrinkwrap.json": lock_text({})}
    assert run_project(tmp_path, staged, "true", files=extra)[0] == 3
    assert "overrides package-lock.json" in capsys.readouterr().err


@pytest.mark.parametrize(
    "name",
    [
        "npm-shrinkwrap.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "bun.lock",
        "bun.lockb",
    ],
)
def test_other_javascript_locks_exit_3_with_the_supported_one(tmp_path, name, capsys):
    staged = (tmp_path / "npm", HASH)
    assert run_project(tmp_path, staged, "true", lock=name)[0] == 3
    assert "use package-lock.json" in capsys.readouterr().err


@pytest.mark.parametrize(
    "lock",
    [
        "npm-shrinkwrap.json",
        "pnpm-lock.yaml",
        "web/pnpm-lock.yaml",
        "yarn.lock",
        "bun.lock",
        "bun.lockb",
    ],
)
def test_the_source_job_rejects_unsupported_javascript_locks(tmp_path, lock):
    work, bare = tmp_path / "work", tmp_path / "repositories/project.git"
    target = work / lock
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\xff\xfe not utf-8")
    _git(work, "init", "-q", "-b", "main")
    _git(work, "add", ".")
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.test")
    _git(work, *identity, "commit", "-qm", "initial")
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    head = (work / ".git/refs/heads/main").read_text().strip()
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    setpriv = stub_bin / "setpriv"
    # Run unprivileged without root by stripping setpriv's leading flags.
    setpriv.write_text(
        '#!/bin/sh\nwhile [ "${1#-}" != "$1" ]; do shift; done\nexec "$@"\n'
    )
    setpriv.chmod(0o755)
    chmod = stub_bin / "chmod"
    chmod.write_text("#!/bin/sh\nexit 0\n")
    chmod.chmod(0o755)
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(f"[safe]\n\tdirectory = {bare}\n")
    env = {
        "PATH": f"{stub_bin}:/usr/local/bin:/usr/bin:/bin",
        "ORIGIN": f"file://{tmp_path / 'repositories'}",
        "REPOSITORY": "project",
        "HEAD": head,
        "LOCK": lock,
        "CACHE": str(tmp_path / "cache"),
        "READ_TOKEN": "synthetic",
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "GIT_CONFIG_SYSTEM": str(gitconfig),
    }
    result = subprocess.run(  # noqa: S603 -- runs the shipped source script locally
        ["bash", "-c", source_script()],  # noqa: S607
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    name = Path(lock).name
    expected = (
        f"{name} is not supported: use package-lock.json or a hash-locked "
        "requirements file"
    )
    assert result.returncode != 0
    assert expected in result.stderr
    assert "UnicodeDecodeError" not in result.stderr
    assert "pip" not in result.stderr


def test_an_npm_project_without_downloads_or_node_exits_3(tmp_path, capsys):
    staged = (tmp_path / "npm", HASH)
    (staged[0] / "cache").mkdir(parents=True)
    (tmp_path / "a").mkdir()
    assert run_project(tmp_path / "a", staged, "true")[0] == 3
    assert "holds no npm packages" in capsys.readouterr().err
    (staged[0] / "cache/content").touch()
    (tmp_path / "b").mkdir()
    assert run_project(tmp_path / "b", staged, "true")[0] == 3
    assert "no pinned Node.js" in capsys.readouterr().err


def test_both_lanes_use_the_same_node_version():
    """The npm that fills the cache is the npm that reads it."""
    dockerfile = (ROOT / "qualification/ci/forgejo-runner.Dockerfile").read_text()
    version = re.search(r"^FROM node:([\d.]+)-", dockerfile, re.M)
    assert version
    assert f'node = "{version.group(1)}"' in (ROOT / "mise.toml").read_text()
