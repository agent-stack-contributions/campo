"""Check which Paperclip identity can receive the standing lead's credential."""

import json
from unittest.mock import Mock, call

import pytest

from campo_app.sandbox import lead_access, team


@pytest.mark.parametrize(
    ("identity", "allowed"),
    [
        (("lead", "hermes_gateway", "ready"), True),
        (("teammate", "hermes_gateway", "ready"), False),
        (("lead", "hermes_local", "ready"), False),
        (("lead", "hermes_gateway", "provisioning"), False),
    ],
)
def test_standing_key_requires_the_ready_gateway_project_lead(
    tmp_path, monkeypatch, identity, allowed
):
    project_lead, adapter, state = identity
    directory = tmp_path / "team"
    directory.mkdir()
    policy = {
        "paperclipApiUrl": "http://127.0.0.1:8000",
        "companyId": "company",
        "projectId": "project",
    }
    (directory / team.POLICY).write_text(json.dumps(policy))
    (directory / "forgejo-agent-access.json").write_text("{}")
    lead = Mock(headers={})
    lead.object.return_value = {"id": "lead"}
    monkeypatch.setattr(lead_access, "Api", Mock(return_value=lead))
    owner = Mock()
    owner.object.side_effect = [
        {
            "id": "lead",
            "companyId": "company",
            "adapterType": adapter,
            "adapterConfig": {"apiBaseUrl": "https://campo-hermes:8443"},
            "lifecycleState": state,
        },
        {"leadAgentId": project_lead},
    ]
    monkeypatch.setattr(team, "paperclip_owner", Mock(return_value=owner))
    access = Mock()
    access.read_secret.return_value = b"fixture"
    access.uuid.side_effect = str
    access.Enrollment.approved.return_value.repository = f"{team.ORGANIZATION}/demo"
    monkeypatch.setattr(lead_access, "import_module", Mock(return_value=access))
    access.Reconciler.return_value.git_config = "[credential]"
    container = Mock(return_value="fixture")
    monkeypatch.setattr(lead_access, "container", container)
    docker = Mock(return_value="")
    monkeypatch.setattr(lead_access, "docker", docker)
    forge = Mock(origin="http://127.0.0.1:3000")

    if allowed:
        lead_access.enroll(directory, forge, "demo")
        access.Enrollment.approved.assert_called_once_with(
            {}, "company", "project", "lead", "developer"
        )
        access.Reconciler.return_value.enroll_credential.assert_called_once()
        # The lead gets the same Git credential helper config as hired agents.
        assert docker.call_args.kwargs["data"] == "[credential]"
        # It lands in the profile the lead runs as (campo-agent), where the token is
        # stored, not the profile named by the Paperclip agent id.
        assert docker.call_args.args[-1] == (
            "/opt/data/profiles/campo-agent/home/.gitconfig"
        )
        assert access.Reconciler.call_args.args[-1] == team.GIT_ORIGIN
    else:
        with pytest.raises(
            RuntimeError, match="not bound to the standing Hermes gateway"
        ):
            lead_access.enroll(directory, forge, "demo")
        access.read_secret.assert_called_once_with(str(tmp_path / "paperclip-lead-key"))
        access.Enrollment.approved.assert_not_called()
        access.Reconciler.assert_not_called()
        container.assert_not_called()

    lead.object.assert_called_once_with("/api/agents/me")
    assert owner.object.call_args_list == [
        call("/api/agents/lead"),
        call("/api/projects/project"),
    ]
