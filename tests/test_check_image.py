"""Hold the pinned check image, its entry point and the known-failure list to the spec."""

import hashlib
import json
import re
import shutil
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "qualification/check/campo-check"
# Baseline offline-container failures tracked in CAM-65; lower as CAM-65 fixes them.
KNOWN_FAILURE_CAP = 7
ENTRY_FIELDS = {"id", "reason", "follow_up", "owner", "remove_when"}


def load_entry_point():
    loader = SourceFileLoader("campo_check", str(SCRIPT))
    spec = spec_from_loader("campo_check", loader)
    assert spec is not None
    module = module_from_spec(spec)
    loader.exec_module(module)
    return module


check = load_entry_point()


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)  # noqa: S603, S607


def make_prefix(tmp_path, tree_text="tree"):
    """A stand-in for the installed check prefix and its pinned venv python.

    campo-check runs the nested `python -m pytest` through clean_env(), which
    strips the ambient environment. The installed prefix venv's python imports
    pytest from its own site-packages, so this stand-in must be just as
    self-contained: it carries the running interpreter's import path.
    """
    prefix = tmp_path / "prefix"
    (prefix / "venv/bin").mkdir(parents=True)
    wrapper = prefix / "venv/bin/python"
    dirs = (str(e) for e in sys.path if e and Path(e).is_dir())
    import_path = ":".join(dict.fromkeys(dirs))
    wrapper.write_text(
        f'#!/bin/sh\nexport PYTHONPATH="{import_path}"\nexec "{sys.executable}" "$@"\n'
    )
    wrapper.chmod(0o755)
    (prefix / "MANIFEST").write_text(tree_text)
    return prefix


def make_repo(tmp_path, prefix, tests, known="[]\n", pinned=None):
    repo = tmp_path / "repo"
    (repo / "config/catalog").mkdir(parents=True)
    (repo / "qualification/quality").mkdir(parents=True)
    (repo / "tests").mkdir()
    tasks = "".join(
        f'[tasks."quality:{name}"]\nrun = "true"\n\n' for name in check.TASKS
    )
    (repo / "mise.toml").write_text(tasks)
    tree = (
        pinned
        or "sha256:" + hashlib.sha256((prefix / "MANIFEST").read_bytes()).hexdigest()
    )
    (repo / "config/catalog/check-image.yml").write_text(
        f"check_image:\n  image_id: unbuilt\n  tree: {tree}\n"
    )
    (repo / "qualification/quality/known-failures.yml").write_text(known)
    (repo / "tests/test_sample.py").write_text(tests)
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.test",
        "commit",
        "-qm",
        "base",
    )
    return repo


def run(repo, prefix, out):
    return check.main(
        [
            "--prefix",
            str(prefix),
            "run",
            "HEAD",
            "--source",
            str(repo),
            "--output",
            str(out),
        ]
    )


PASSING = "def test_a():\n    pass\n"
FAILING = PASSING + "def test_b():\n    assert False\n"


def test_green_when_everything_passes(tmp_path):
    prefix = make_prefix(tmp_path)
    repo = make_repo(tmp_path, prefix, PASSING)
    assert run(repo, prefix, tmp_path / "a.json") == 0


def test_unlisted_failure_is_red(tmp_path):
    prefix = make_prefix(tmp_path)
    repo = make_repo(tmp_path, prefix, FAILING)
    assert run(repo, prefix, tmp_path / "a.json") == 1
    document = json.loads((tmp_path / "a.json").read_text())
    assert document["unlisted_failures"] == ["tests/test_sample.py::test_b"]


def test_listed_failure_is_green_and_stale_entry_is_red(tmp_path):
    prefix = make_prefix(tmp_path)
    known = "- id: tests/test_sample.py::test_b\n  reason: r\n"
    repo = make_repo(tmp_path, prefix, FAILING, known=known)
    assert run(repo, prefix, tmp_path / "a.json") == 0
    stale = tmp_path / "stale"
    stale.mkdir()
    repo = make_repo(stale, prefix, PASSING, known=known)
    assert run(repo, prefix, stale / "a.json") == 1
    document = json.loads((stale / "a.json").read_text())
    assert document["stale_entries"] == ["tests/test_sample.py::test_b"]


def test_wrong_tree_exits_3_and_produces_no_results(tmp_path):
    prefix = make_prefix(tmp_path)
    repo = make_repo(tmp_path, prefix, PASSING, pinned="sha256:" + "0" * 64)
    assert run(repo, prefix, tmp_path / "a.json") == 3
    assert not (tmp_path / "a.json").exists()


def test_shallow_clone_exits_3(tmp_path):
    prefix = make_prefix(tmp_path)
    repo = make_repo(tmp_path, prefix, PASSING)
    shallow = tmp_path / "shallow"
    git(tmp_path, "clone", "-q", "--depth=1", f"file://{repo}", str(shallow))
    assert run(shallow, prefix, tmp_path / "a.json") == 3


def test_caller_run_gates_are_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("RUN_DOCKER_TESTS", "1")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid")
    monkeypatch.setenv("PIP_INDEX_URL", "http://index.invalid")
    env = check.clean_env(make_prefix(tmp_path), tmp_path, tmp_path)
    assert not [name for name in env if name.startswith("RUN_")]
    assert {"HTTPS_PROXY", "PIP_INDEX_URL"}.isdisjoint(env)


def test_compare_exits_0_only_for_identical_results(tmp_path):
    base = {"commit": "c", "tree": "t", "results": {"x": "pass", "y": "fail"}}
    other = {**base, "results": {"x": "pass", "y": "pass"}}
    paths = []
    for index, document in enumerate((base, base, other)):
        path = tmp_path / f"{index}.json"
        path.write_text(json.dumps(document))
        paths.append(str(path))
    assert check.main(["compare", paths[0], paths[1]]) == 0
    assert check.main(["compare", paths[0], paths[2]]) == 1


def test_pin_inputs_match_the_files():
    """A lockfile, Dockerfile or entry-point change without a re-pin is red."""
    pinned = yaml.safe_load((ROOT / "config/catalog/check-image.yml").read_text())[
        "check_image"
    ]
    assert pinned["inputs"] == check.input_digests(ROOT)


def test_unbuilt_pin_is_the_only_unpinned_state():
    pinned = yaml.safe_load((ROOT / "config/catalog/check-image.yml").read_text())[
        "check_image"
    ]
    for field in ("image_id", "tree"):
        assert pinned[field] == "unbuilt" or re.fullmatch(
            r"sha256:[0-9a-f]{64}", pinned[field]
        )


def test_known_failures_are_bounded_and_complete():
    entries = yaml.safe_load(
        (ROOT / "qualification/quality/known-failures.yml").read_text()
    )
    assert isinstance(entries, list)
    assert len(entries) <= KNOWN_FAILURE_CAP
    for entry in entries:
        assert set(entry) == ENTRY_FIELDS
        assert all(str(value).strip() for value in entry.values())
        assert re.fullmatch(r"CAM-\d+", entry["follow_up"])


def test_audit_is_not_part_of_check_or_security():
    import tomllib

    tasks = tomllib.loads((ROOT / "mise.toml").read_text())["tasks"]
    assert "quality:audit" not in tasks["check"]["depends"]
    assert not [c for c in tasks["quality:security"]["run"] if "audit" in c]
    assert any("pip-audit" in c for c in tasks["quality:audit"]["run"])


def test_new_paths_have_explicit_owners():
    owners = (ROOT / ".github/CODEOWNERS").read_text()
    for path in (
        "/config/catalog/check-image.yml",
        "/components/build/check.Dockerfile",
        "/qualification/check/",
    ):
        assert f"\n{path} @henss" in owners


def test_dockerfile_verifies_galaxy_hashes_and_drops_privileges():
    text = (ROOT / "components/build/check.Dockerfile").read_text()
    assert text.count("sha256sum -c") >= 2
    assert "USER 65534:65534" in text
    assert "ENTRYPOINT []" in text


def test_reference_workflow_is_marked_non_reference():
    text = (ROOT / ".github/workflows/quality.yml").read_text()
    assert "Non-reference" in text


def test_bad_revision_is_environment_unusable(tmp_path):
    prefix = make_prefix(tmp_path)
    repo = make_repo(tmp_path, prefix, PASSING)
    code = check.main(
        [
            "--prefix",
            str(prefix),
            "run",
            "no-such-rev",
            "--source",
            str(repo),
            "--output",
            str(tmp_path / "a.json"),
        ]
    )
    assert code == 3
    assert not (tmp_path / "a.json").exists()


def test_pytest_crash_is_environment_unusable(tmp_path):
    prefix = make_prefix(tmp_path)
    repo = make_repo(tmp_path, prefix, PASSING)
    (repo / "tests/conftest.py").write_text("import not_a_module_xyz\n")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@e.test", "commit", "-qm", "x")
    assert run(repo, prefix, tmp_path / "a.json") == 3
    assert not (tmp_path / "a.json").exists()


def test_missing_tool_is_environment_unusable(tmp_path):
    prefix = make_prefix(tmp_path)
    repo = make_repo(tmp_path, prefix, PASSING)
    mise = (
        (repo / "mise.toml")
        .read_text()
        .replace('run = "true"', 'run = "campo-no-such-tool"', 1)
    )
    (repo / "mise.toml").write_text(mise)
    git(repo, "add", ".")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@e.test", "commit", "-qm", "x")
    assert run(repo, prefix, tmp_path / "a.json") == 3


def test_unwritable_scratch_is_environment_unusable(tmp_path, monkeypatch):
    prefix = make_prefix(tmp_path)
    repo = make_repo(tmp_path, prefix, PASSING)

    def boom(self, *a, **k):
        raise OSError("read-only")

    monkeypatch.setattr(check.Path, "symlink_to", boom)
    assert run(repo, prefix, tmp_path / "a.json") == 3


def test_result_records_image_id_and_os(tmp_path):
    prefix = make_prefix(tmp_path)
    repo = make_repo(tmp_path, prefix, PASSING)
    run(repo, prefix, tmp_path / "a.json")
    document = json.loads((tmp_path / "a.json").read_text())
    assert document["image_id"] == "unbuilt"
    assert document["os"]


def test_node_ids_keep_spaces(tmp_path):
    prefix = make_prefix(tmp_path)
    tests = "import pytest\n@pytest.mark.parametrize('v', ['a b'])\ndef test_p(v):\n    assert False\n"
    repo = make_repo(tmp_path, prefix, tests)
    run(repo, prefix, tmp_path / "a.json")
    document = json.loads((tmp_path / "a.json").read_text())
    assert document["unlisted_failures"] == ["tests/test_sample.py::test_p[a b]"]


def test_known_failure_ids_may_be_quoted(tmp_path):
    prefix = make_prefix(tmp_path)
    known = '- id: "tests/test_sample.py::test_b"\n  reason: r\n'
    repo = make_repo(tmp_path, prefix, FAILING, known=known)
    assert run(repo, prefix, tmp_path / "a.json") == 0


def test_dockerfile_galaxy_versions_match_requirements_yml():
    """requirements.yml pins commits; the comment after each one names the release."""
    requirements = (ROOT / "requirements.yml").read_text()
    collections = yaml.safe_load(requirements)["collections"]
    dockerfile = (ROOT / "components/build/check.Dockerfile").read_text()
    fetched = dict(re.findall(r"^    fetch community-(\S+) (\S+) ", dockerfile, re.M))
    pinned = {}
    for item in collections:
        assert re.fullmatch(r"[0-9a-f]{40}", item["version"])
        release = re.search(rf"{item['version']} # (\S+)$", requirements, re.M)
        assert release, f"name the release of {item['name']} after its commit"
        project = item["name"].rsplit("/community.", 1)[1].removesuffix(".git")
        pinned[project] = release[1]
    # The published collection carries a major-version suffix its repository lacks.
    assert {re.sub(r"_v\d+$", "", name): v for name, v in fetched.items()} == pinned


def test_pin_inputs_cover_check_pins():
    assert "CHECK_MISE_SHA256" in check.input_digests(ROOT)


def commit_all(repo, message="x"):
    git(repo, "add", ".")
    git(
        repo, "-c", "user.name=t", "-c", "user.email=t@e.test", "commit", "-qm", message
    )


def test_rev_is_resolved_in_the_source_not_the_scratch_clone(tmp_path):
    """N1: a remote-tracking ref that only exists in the source must be honoured."""
    prefix = make_prefix(tmp_path)
    repo = make_repo(tmp_path, prefix, PASSING)
    (repo / "tests/test_sample.py").write_text(FAILING)
    commit_all(repo, "bad")
    bad = subprocess.run(
        ["git", "rev-parse", "HEAD"],  # noqa: S607
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    git(repo, "update-ref", "refs/remotes/origin/main", bad)
    git(repo, "reset", "-q", "--hard", "HEAD~1")  # local branch is stale and green
    out = tmp_path / "a.json"
    code = check.main(
        [
            "--prefix",
            str(prefix),
            "run",
            "origin/main",
            "--source",
            str(repo),
            "--output",
            str(out),
        ]
    )
    assert code == 1
    assert json.loads(out.read_text())["commit"] == bad


def test_failing_subtest_is_red(tmp_path):
    """N2: a SUBFAILED line (pytest 9) must not be dropped."""
    prefix = make_prefix(tmp_path)
    repo = make_repo(tmp_path, prefix, PASSING)
    (repo / "tests/conftest.py").write_text(
        "def pytest_sessionfinish(session, exitstatus):\n    session.exitstatus = 1\n"
    )
    commit_all(repo)
    assert (
        run(repo, prefix, tmp_path / "a.json") == 3
    )  # exit 1 with no parsed failure: no verdict


@pytest.mark.parametrize(
    ("line", "node"),
    [
        ("XPASS tests/t.py::test_x", "tests/t.py::test_x"),
        ("PASSED tests/t.py::test_p[a b]", "tests/t.py::test_p[a b]"),
    ],
)
def test_report_lines_match_pytest_9_output(line, node):
    match = check.OUTCOME.match(line)
    assert match
    assert match.group(2) == node
    assert not check.OUTCOME.match("SUBFAILED(i=1) tests/t.py::T::test_a")


@pytest.mark.parametrize(
    "line",
    [
        "SUBFAILED(i=1) tests/t.py::T::test_a - boom",
        "SUBFAILED[msg] (i=1) tests/t.py::T::test_a",
        "SUBFAILED[a]b] (i=1) tests/t.py::T::test_a",
        "SUBFAILED[(1, 2)] (pair=(1, 2)) tests/t.py::T::test_a - x",
    ],
)
def test_subfailed_lines_are_attributed_to_the_parent(line):
    results = {"tests/t.py::T::test_a": "pass", "tests/t.py::T::test_aa": "pass"}
    assert check.attribute_subtest(line, results) == "tests/t.py::T::test_a"
    assert (
        check.attribute_subtest("SUBFAILED[x] (i=1) other", results)
        == check.SUBTESTS_NODE
    )


SUBTESTS = (
    "import unittest\n\n\n"
    "class T(unittest.TestCase):\n"
    "    def test_a(self):\n"
    "        for i in range(3):\n"
    "            with self.subTest(i=i):\n"
    "                self.assertNotEqual(i, 1)\n"
)


def test_real_failing_subtest_is_red_even_though_the_parent_passes(tmp_path):
    prefix = make_prefix(tmp_path)
    repo = make_repo(tmp_path, prefix, SUBTESTS)
    out = tmp_path / "a.json"
    assert run(repo, prefix, out) == 1
    results = json.loads(out.read_text())["results"]
    assert results["tests/test_sample.py::T::test_a"] == "fail"


def test_non_strict_xpass_is_a_pass_and_strict_xpass_is_red(tmp_path):
    prefix = make_prefix(tmp_path)
    loose = (
        "import pytest\n\n\n@pytest.mark.xfail(strict=False)\ndef test_x():\n    pass\n"
    )
    repo = make_repo(tmp_path, prefix, loose)
    out = tmp_path / "a.json"
    assert run(repo, prefix, out) == 0
    assert (
        json.loads(out.read_text())["results"]["tests/test_sample.py::test_x"] == "pass"
    )
    shutil.rmtree(repo)
    strict = loose.replace("False", "True")
    repo = make_repo(tmp_path, prefix, strict)
    assert run(repo, prefix, out) == 1


def test_unwritable_output_and_scratch_are_environment_unusable(tmp_path, monkeypatch):
    """N3: mkdtemp and --output failures exit 3, not a traceback."""
    prefix = make_prefix(tmp_path)
    repo = make_repo(tmp_path, prefix, PASSING)
    blocker = tmp_path / "file"
    blocker.write_text("x")
    assert run(repo, prefix, blocker / "a.json") == 3

    def boom(*a, **k):
        raise OSError("read-only")

    monkeypatch.setattr(check.tempfile, "mkdtemp", boom)
    assert run(repo, prefix, tmp_path / "b.json") == 3


TRICKY_SUBTESTS = (
    "import unittest\n\n\n"
    "class T(unittest.TestCase):\n"
    "    def test_pair(self):\n"
    "        with self.subTest(pair=(1, 2)):\n"
    "            self.fail('x')\n"
    "    def test_expr(self):\n"
    "        with self.subTest(expr='f(x)'):\n"
    "            self.fail('x')\n"
    "    def test_bracket(self):\n"
    "        with self.subTest('a]b'):\n"
    "            self.fail('x')\n"
    "    def test_newline(self):\n"
    "        with self.subTest('a\\nb'):\n"
    "            self.fail('x')\n"
)


def test_subtest_reprs_with_brackets_and_parens_stay_red_next_to_a_listed_failure(
    tmp_path,
):
    prefix = make_prefix(tmp_path)
    repo = make_repo(tmp_path, prefix, TRICKY_SUBTESTS)
    names = ("pair", "expr", "bracket", "newline")
    listed = "".join(
        f"- id: tests/test_sample.py::T::test_{n}\n  reason: r\n  follow_up: CAM-1\n"
        "  owner: o\n  remove_when: w\n"
        for n in names[:1]
    )
    (repo / "qualification/quality/known-failures.yml").write_text(listed)
    commit_all(repo)
    out = tmp_path / "a.json"
    assert run(repo, prefix, out) == 1
    document = json.loads(out.read_text())
    for name in names[1:]:
        assert document["results"][f"tests/test_sample.py::T::test_{name}"] == "fail"
    assert "tests/test_sample.py::T::test_pair" not in document["unlisted_failures"]
    assert len(document["unlisted_failures"]) == 3
