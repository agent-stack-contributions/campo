"""Walk real native pages; incomplete or overlapping grants must never pass admission."""

import pytest


@pytest.mark.parametrize("forge", [{"page_cap": 50}, {"page_cap": 20}], indirect=True)
def test_complete_audit_covers_every_native_page(forge):
    status, settings = forge.api("owner", "GET", "/settings/api")
    assert status == 200
    cap = settings["max_response_items"]
    for number in range(cap + 1):
        status, body = forge.api(
            "owner",
            "POST",
            "/orgs/sample-studio/teams",
            {
                "name": f"pagination-{number}",
                "permission": "read",
                "units": ["repo.code"],
                "includes_all_repositories": False,
                "can_create_org_repo": False,
            },
        )
        assert status == 201, body
    status, teams = forge.api("owner", "GET", "/orgs/sample-studio/teams?limit=100")
    assert status == 200
    assert len(teams) == cap
    forge.policy()
    assert "changed=0 " in forge.policy()
    forge.events.append(
        {
            "case": "native-complete-pagination",
            "server_page_cap": cap,
            "requested_limit": 100,
            "first_page_count": len(teams),
            "total_organization_teams": cap + 5,
        }
    )
