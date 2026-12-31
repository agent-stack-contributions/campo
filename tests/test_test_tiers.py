"""CAM-81: the test tiers themselves: markers, capability gating, hermeticity."""

import os
import socket
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = REPO_ROOT / "pyproject.toml"

#: Marks that pytest registers itself; every other mark must be declared in
#: ``[tool.pytest.ini_options].markers`` because ``--strict-markers`` is on.
BUILTIN_MARKS = frozenset(
    {
        "filterwarnings",
        "parametrize",
        "skip",
        "skipif",
        "usefixtures",
        "xfail",
    }
)

CONTRACT_MARKERS = frozenset(
    {
        "requires_docker",
        "requires_kvm",
        "requires_network",
        "requires_node",
        "writable_repo",
    }
)


def pytest_options() -> dict[str, Any]:
    """The ``[tool.pytest.ini_options]`` table of ``pyproject.toml``."""
    with PYPROJECT.open("rb") as handle:
        document: dict[str, Any] = tomllib.load(handle)
    options: dict[str, Any] = document["tool"]["pytest"]["ini_options"]
    return options


def registered_markers() -> set[str]:
    return {entry.split(":", 1)[0].strip() for entry in pytest_options()["markers"]}


def used_markers() -> set[str]:
    """Every ``pytest.mark.<name>`` used by the test suite."""
    marks = set()
    for path in sorted((REPO_ROOT / "tests").rglob("*.py")):
        if path == Path(__file__):
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if "pytest.mark." not in line:
                continue
            for name in line.split("pytest.mark.")[1:]:
                marks.add(name.split("(")[0].split("[")[0].strip())
    return marks - {""}


def test_strict_markers_is_enabled():
    assert "--strict-markers" in pytest_options()["addopts"]


def test_passing_tmp_paths_are_not_retained():
    assert pytest_options().get("tmp_path_retention_policy") == "failed"


def test_the_tier_contract_markers_are_registered():
    assert CONTRACT_MARKERS <= registered_markers()


def test_every_marker_used_under_tests_is_registered():
    assert used_markers() - registered_markers() - BUILTIN_MARKS == set()


def test_capability_probes_cover_every_capability_marker(tier_helpers):
    probed = tier_helpers.capabilities()
    assert set(probed) == set(tier_helpers.CAPABILITY_MARKERS)
    for marker, capability in probed.items():
        assert capability.detail, marker


def test_an_unmet_capability_explains_itself_and_is_not_required_by_default(
    tier_helpers,
):
    probed = {"requires_docker": tier_helpers.Capability(False, "docker: not on PATH")}
    block = tier_helpers.capability_block("requires_docker", probed, frozenset())
    assert block is not None
    assert block.fail is False
    assert block.reason == "requires_docker: docker: not on PATH"
    assert tier_helpers.capability_block(
        "requires_docker", probed, frozenset({"docker"})
    ) == (tier_helpers.CapabilityBlock(True, block.reason))


def test_a_met_capability_does_not_block(tier_helpers):
    probed = {"requires_kvm": tier_helpers.Capability(True, "kvm: /dev/kvm is present")}
    assert (
        tier_helpers.capability_block("requires_kvm", probed, frozenset({"kvm"}))
        is None
    )


def run_tier_probe(tmp_path, **env):
    """Run a one-test suite that needs a capability the probe cannot supply."""
    (tmp_path / "conftest.py").write_text(
        (REPO_ROOT / "tests" / "conftest.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (tmp_path / "test_tier.py").write_text(
        textwrap.dedent(
            """
            import pytest


            @pytest.mark.requires_network
            def test_needs_the_network():
                assert True
            """
        ),
        encoding="utf-8",
    )
    environ = dict(os.environ)
    environ.pop("CAMPO_REQUIRE", None)
    environ.pop("PYTEST_ADDOPTS", None)
    environ["PYTHONPATH"] = str(REPO_ROOT)
    environ["CAMPO_NETWORK_PROBE"] = "not-a-hostport"
    environ.update(env)
    return subprocess.run(  # noqa: S603 -- fixed probe suite, never model input
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-rs",
            "-p",
            "no:cacheprovider",
            "-o",
            "markers=requires_network: gated on outbound network access",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        env=environ,
        timeout=120,
        check=False,
    )


def test_an_unmet_capability_skips_with_its_probe_result(tmp_path):
    done = run_tier_probe(tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "1 skipped" in done.stdout
    assert (
        "requires_network: network: CAMPO_NETWORK_PROBE='not-a-hostport'" in done.stdout
    )


def test_a_required_capability_that_is_missing_fails(tmp_path):
    done = run_tier_probe(tmp_path, CAMPO_REQUIRE="network")
    assert done.returncode == 1, done.stdout + done.stderr
    # a failure raised in setup is reported as an error, never as a skip
    assert "CAMPO_REQUIRE requires it" in done.stdout
    assert "1 skipped" not in done.stdout


@pytest.mark.writable_repo
def test_hermetic_repo_is_a_writable_copy_outside_the_checkout(hermetic_repo):
    assert hermetic_repo.is_dir()
    assert hermetic_repo != REPO_ROOT
    assert REPO_ROOT not in hermetic_repo.parents
    scratch = hermetic_repo / "writable.txt"
    scratch.write_text("written by a test\n", encoding="utf-8")
    assert scratch.read_text(encoding="utf-8") == "written by a test\n"


@pytest.mark.writable_repo
def test_hermetic_repo_pins_home_git_and_xdg_state(hermetic_repo, tmp_path):
    home = Path(os.environ["HOME"])
    assert home == tmp_path / "home"
    assert Path(os.environ["GIT_CONFIG_GLOBAL"]).parent == home
    assert os.environ["GIT_CONFIG_NOSYSTEM"] == "1"
    assert "GIT_DIR" not in os.environ
    for variable in (
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
    ):
        assert Path(os.environ[variable]).parent == home


@pytest.mark.writable_repo
def test_hermetic_repo_blocks_outbound_network_and_keeps_loopback(hermetic_repo):
    with pytest.raises(OSError, match="blocked by the hermetic_repo fixture"):
        socket.create_connection(("192.0.2.1", 80), timeout=2)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        with socket.create_connection(listener.getsockname(), timeout=2) as client:
            assert client.getpeername() == listener.getsockname()


@pytest.mark.writable_repo
def test_a_test_writing_into_the_hermetic_copy_leaves_the_checkout_alone(
    hermetic_repo, tier_helpers
):
    before = tier_helpers.checkout_status()
    (hermetic_repo / "control_plane" / "leaked.py").write_text("", encoding="utf-8")
    assert tier_helpers.checkout_status() == before


def test_hermetic_env_pins_ansible_temp_directories(hermetic):
    env = hermetic.env()
    for variable in ("ANSIBLE_LOCAL_TEMP", "ANSIBLE_REMOTE_TEMP"):
        path = Path(env[variable])
        assert path.is_relative_to(hermetic.scratch)
