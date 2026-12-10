"""Organization seeds and safe retries through native APIs."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from control_plane.sandbox import organization, settings, team

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("name", "peers"),
    [
        ("campo-development", ["engineering", "architecture", "quality", "product"]),
        ("maintainer-team", ["maintenance", "review"]),
    ],
)
def test_examples_load_as_sandbox_seeds(name, peers):
    loaded = settings.load(
        ROOT / f"examples/sandbox/{name}.yml", default_revision=lambda: "a" * 40
    )
    assert [peer["id"] for peer in loaded["organization"]["peers"]] == peers
    assert loaded.get("board", False) is (name == "campo-development")
    assert settings.applied(loaded) == loaded


def test_seed_refuses_repeated_names():
    peer = {
        "id": "review",
        "name": "Review",
        "instructions": "Check the work.",
        "can_hire": False,
    }
    with pytest.raises(ValueError, match="unique IDs and names"):
        settings.organization_seed(
            {
                "lead_instructions": "Coordinate.",
                "peers": [peer, peer | {"id": "other", "name": "review"}],
            }
        )


def test_seed_does_not_adopt_an_agent_by_name():
    api = Mock()
    api.call.return_value = [{"name": "Reviewer", "metadata": None}]
    with pytest.raises(RuntimeError, match="uses the sandbox peer's name"):
        organization.native_peer(api, "company", {"id": "reviewer", "name": "Reviewer"})
    api.call.assert_called_once_with("/api/companies/company/agents")


def test_seed_resumes_after_partial_setup_and_preserves_a_completed_team(
    tmp_path, monkeypatch
):
    organization.save(
        tmp_path,
        {
            "lead_instructions": "Coordinate.",
            "peers": [
                {"id": "first", "name": "First"},
                {"id": "second", "name": "Second"},
            ],
        },
    )
    (tmp_path / team.POLICY).write_text('{"companyId": "company"}')
    forge = Mock()
    owner = Mock()
    protect = Mock()
    monkeypatch.setattr(organization, "protect", protect)
    monkeypatch.setattr(team, "paperclip_owner", Mock(return_value=owner))
    create = Mock(
        side_effect=lambda _api, _company, peer, _dir=None: {"id": peer["id"]}
    )
    configure = Mock(side_effect=[None, RuntimeError("interrupted"), None])
    from control_plane.sandbox import staffing

    monkeypatch.setattr(organization, "native_peer", create)
    monkeypatch.setattr(staffing, "settle", configure)

    with pytest.raises(RuntimeError, match="interrupted"):
        organization.enroll(tmp_path, forge, "project")
    organization.enroll(tmp_path, forge, "project")
    organization.enroll(tmp_path, forge, "project")

    assert [call.args[2]["id"] for call in create.call_args_list] == [
        "first",
        "second",
        "second",
    ]
    assert protect.call_count == 2
    assert json.loads((tmp_path / "organization-seeded.json").read_text()) == {
        "first": "first",
        "second": "second",
    }
