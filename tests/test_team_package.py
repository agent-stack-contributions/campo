"""Team packages become the same seed as an `organization` block written by hand."""

import shutil
from pathlib import Path

import pytest
import yaml

from control_plane.sandbox import organization, settings, staffing, team_package

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/sandbox/product-team"
REVISION = "a" * 40


@pytest.fixture
def package(tmp_path):
    return Path(shutil.copytree(EXAMPLE / "team", tmp_path / "team"))


def edit(path, old, new):
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))


def load_example(folder, monkeypatch):
    monkeypatch.setattr(
        settings,
        "host_settings",
        lambda: {
            "connections": {
                "codex": {"endpoint": "http://127.0.0.1:18000/v1"},
                "claude": {"endpoint": "http://127.0.0.1:18001/v1"},
            }
        },
    )
    return settings.load(folder / "sandbox.yml", default_revision=lambda: REVISION)


def test_the_product_team_loads_as_a_complete_seed(monkeypatch):
    loaded = load_example(EXAMPLE, monkeypatch)
    seed = loaded["organization"]
    assert seed.keys() == {"lead_instructions", "peers"}
    assert seed["lead_instructions"].startswith("You lead delivery.")
    peers = {peer["id"]: peer for peer in seed["peers"]}
    assert peers.keys() == {
        "architect",
        "designer",
        "engineer",
        "reviewer",
        "usability-reviewer",
    }
    for peer in peers.values():
        assert peer["reports_to"] == "lead"
        assert peer["can_hire"] is False
        assert "---" not in peer["instructions"]
    assert peers["architect"]["role"] == "architecture"
    # A code review sent to the qa pool must not reach the usability reviewer.
    assert peers["reviewer"]["role"] != peers["usability-reviewer"]["role"]
    assert loaded["agent_models"].keys() == {
        "architect",
        "reviewer",
        "usability-reviewer",
    }
    # Saved state holds the resolved team, so it no longer needs the package folder.
    assert settings.applied(loaded) == loaded


def test_the_example_settings_file_avoids_compact_yaml():
    """Paperclip's importer ignores compact mappings and falls back to its defaults."""
    text = (EXAMPLE / "team/.paperclip.yaml").read_text()
    settings_lines = [li for li in text.splitlines() if not li.lstrip().startswith("#")]
    assert not any("{" in line for line in settings_lines)
    assert yaml.safe_load(text)["schema"] == "paperclip/v1"


def test_a_package_carries_staffing_choices_and_hires_managers_first(package):
    edit(
        package / "agents/designer/AGENTS.md",
        "reportsTo: product-lead",
        "reportsTo: engineer",
    )
    edit(
        package / ".paperclip.yaml",
        "      canCreateAgents: false\n    metadata:\n      campoRole: engineering",
        "      canCreateAgents: true\n    metadata:\n      campoRole: engineering\n"
        "      campoSeniority: senior\n      campoModel: builder",
    )
    seed = settings.organization_seed(team_package.load(package))
    order = [peer["id"] for peer in seed["peers"]]
    assert order.index("engineer") < order.index("designer")
    peers = {peer["id"]: peer for peer in seed["peers"]}
    assert peers["designer"]["reports_to"] == "engineer"
    spec = staffing.spec_of(organization.peer_spec(peers["engineer"]))
    assert spec["access"] == "engineer"
    assert spec["role"] == "engineering"
    assert spec["seniority"] == "senior"
    assert spec["model"] == "builder"
    assert spec["permissions"]["canCreateAgents"] is True


def test_agents_cannot_hire_unless_the_package_says_so(package):
    (package / ".paperclip.yaml").unlink()
    assert not any(peer["can_hire"] for peer in team_package.load(package)["peers"])


def remove_company(root):
    (root / "COMPANY.md").unlink()


def other_schema(root):
    edit(root / "COMPANY.md", "agentcompanies/v1", "agentcompanies/v2")


def other_settings_schema(root):
    edit(root / ".paperclip.yaml", "paperclip/v1", "paperclip/v2")


def add_task(root):
    (root / "tasks").mkdir()


def misspelled_settings(root):
    (root / ".paperclip.yaml").rename(root / ".paperclip.yml")


def no_agents(root):
    shutil.rmtree(root / "agents")


def folder_without_agent(root):
    (root / "agents/tester").mkdir()


def loose_file_beside_agents(root):
    (root / "agents/tester.md").write_text("You test.\n")


def companion_file(root):
    (root / "agents/designer/SOUL.md").write_text("Be kind.\n")


def nested_skill(root):
    (root / "agents/designer/skills").mkdir()


def misplaced_metadata(root):
    edit(
        root / "agents/designer/AGENTS.md",
        "title: Designer",
        "metadata:\n  campoRole: design",
    )


def two_leads(root):
    edit(root / "agents/designer/AGENTS.md", "reportsTo: product-lead\n", "")


def unknown_manager(root):
    edit(root / "agents/designer/AGENTS.md", "product-lead", "nobody")


def second_agent_called_lead(root):
    (root / "agents/designer").rename(root / "agents/lead")
    edit(root / "agents/lead/AGENTS.md", "slug: designer", "slug: lead")
    edit(root / ".paperclip.yaml", "  designer:", "  lead:")


def renamed_slug(root):
    edit(root / "agents/designer/AGENTS.md", "slug: designer", "slug: other")


def agent_skills(root):
    edit(root / "agents/designer/AGENTS.md", "title: Designer", "skills: [reuse]")


def no_instructions(root):
    (root / "agents/designer/AGENTS.md").write_text(
        "---\nname: Designer\nreportsTo: product-lead\n---\n"
    )


def no_header(root):
    (root / "agents/designer/AGENTS.md").write_text("You design.\n")


def settings_without_agent(root):
    shutil.rmtree(root / "agents/designer")


def budget(root):
    edit(
        root / ".paperclip.yaml",
        "    role: designer",
        "    role: designer\n    budgetMonthlyCents: 100",
    )


def lead_metadata(root):
    edit(
        root / ".paperclip.yaml",
        "    role: ceo",
        "    role: ceo\n    metadata:\n      campoModel: builder",
    )


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (remove_company, "no COMPANY.md"),
        (other_schema, "agentcompanies/v1"),
        (other_settings_schema, "paperclip/v1"),
        (add_task, "can't load tasks"),
        (misspelled_settings, "can't load .paperclip.yml"),
        (no_agents, "no folder"),
        (folder_without_agent, "no AGENTS.md"),
        (loose_file_beside_agents, "no folder at .*tester.md"),
        (companion_file, "can't load SOUL.md"),
        (nested_skill, "can't load skills"),
        (misplaced_metadata, "unknown fields"),
        (two_leads, "one agent without reportsTo"),
        (unknown_manager, "unknown agent"),
        (second_agent_called_lead, "can use the slug lead"),
        (renamed_slug, "folder name as the slug"),
        (agent_skills, "unknown fields"),
        (no_instructions, "has no instructions"),
        (no_header, "YAML header"),
        (settings_without_agent, "without a folder: designer"),
        (budget, "agent designer mapping"),
        (lead_metadata, "agent_models.lead"),
    ],
)
def test_a_package_campo_cannot_apply_in_full_is_refused(package, change, message):
    change(package)
    with pytest.raises(ValueError, match=message):
        team_package.load(package)


@pytest.mark.parametrize(
    "name",
    [
        "COMPANY.md",
        ".paperclip.yaml",
        "agents",
        "agents/designer",
        "agents/designer/AGENTS.md",
    ],
)
@pytest.mark.parametrize("inside", [False, True])
def test_a_package_with_a_symbolic_link_is_refused_unread(
    package, tmp_path, monkeypatch, name, inside
):
    """A shared package must not copy other host files into agent instructions."""
    target = package / name
    moved = (package if inside else tmp_path) / "elsewhere"
    target.rename(moved)
    target.symlink_to(moved)
    if inside:
        # The link's target is an unknown entry too; keep the link as the only fault.
        monkeypatch.setattr(team_package, "IGNORED", {"elsewhere"})
    monkeypatch.setattr(
        team_package, "document", lambda *_args: pytest.fail("read a file")
    )
    with pytest.raises(ValueError, match="symbolic links"):
        team_package.load(package)


def test_a_dangling_link_is_refused(package):
    (package / "agents/designer/AGENTS.md").unlink()
    (package / "agents/designer/AGENTS.md").symlink_to("missing")
    with pytest.raises(ValueError, match="symbolic links"):
        team_package.load(package)


def test_a_symlinked_package_root_is_refused_unread(package, tmp_path, monkeypatch):
    moved = tmp_path / "real-team"
    package.rename(moved)
    package.symlink_to(moved)
    monkeypatch.setattr(
        team_package, "document", lambda *_args: pytest.fail("read a file")
    )
    with pytest.raises(ValueError, match="symbolic link"):
        team_package.load(package)


def test_resolve_and_settings_load_refuse_a_symlinked_package_root(
    tmp_path, monkeypatch
):
    """`file_ref` must keep the link unresolved so `load` catches it."""
    folder = Path(shutil.copytree(EXAMPLE, tmp_path / "product-team"))
    moved = tmp_path / "real-team"
    (folder / "team").rename(moved)
    (folder / "team").symlink_to(moved)
    monkeypatch.setattr(
        team_package, "document", lambda *_args: pytest.fail("read a file")
    )
    with pytest.raises(ValueError, match="symbolic link"):
        team_package.resolve({"package": "team"}, folder)
    with pytest.raises(ValueError, match="symbolic link"):
        load_example(folder, monkeypatch)


@pytest.mark.parametrize(
    "name",
    ["COMPANY.md", ".paperclip.yaml", "agents/designer/AGENTS.md"],
)
def test_a_directory_where_a_file_is_expected_is_refused(package, name):
    target = package / name
    target.unlink()
    target.mkdir()
    with pytest.raises(ValueError, match="expects a file"):
        team_package.load(package)


def test_a_path_resolving_outside_root_is_refused(package, tmp_path, monkeypatch):
    outside = tmp_path / "outside.md"
    outside.write_text("---\nname: Outside\n---\nSecret.\n")
    original_resolve = Path.resolve

    def escaping_resolve(self, *args, **kwargs):
        if self == package / "COMPANY.md":
            return outside
        return original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", escaping_resolve)
    with pytest.raises(ValueError, match="outside the team package root"):
        team_package.load(package)


def test_files_about_the_package_are_allowed(package):
    expected = team_package.load(package)
    for name in ("README.md", "LICENSE", ".DS_Store", "agents/.DS_Store"):
        (package / name).write_text("Not part of the team.\n")
    (package / ".git").mkdir()
    assert team_package.load(package) == expected


def test_a_package_excludes_a_team_written_in_the_settings(tmp_path):
    with pytest.raises(ValueError, match="either a package"):
        team_package.resolve({"package": "team", "peers": []}, tmp_path)
    by_hand = {"lead_instructions": "Coordinate.", "peers": []}
    assert team_package.resolve(by_hand, tmp_path) is by_hand


def test_editing_the_package_after_the_first_apply_counts_as_a_changed_team(
    tmp_path, monkeypatch
):
    from control_plane.sandbox import lifecycle

    folder = Path(shutil.copytree(EXAMPLE, tmp_path / "product-team"))
    before = load_example(folder, monkeypatch)
    lifecycle.require_same_layout(before, load_example(folder, monkeypatch))
    edit(folder / "team/agents/engineer/AGENTS.md", "You build", "You maintain")
    with pytest.raises(RuntimeError, match="new sandbox"):
        lifecycle.require_same_layout(before, load_example(folder, monkeypatch))
