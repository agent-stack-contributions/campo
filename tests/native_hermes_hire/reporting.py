"""Create reporting fixtures and verify operator notifications."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tests.native_hermes_hire.transport import Http


def create_issue(paperclip: Http, company: str, project: str, title: str) -> Any:
    return paperclip.expect(
        f"/api/companies/{company}/issues",
        {"title": title, "projectId": project},
        status=201,
    )


def check_operator_unblock_notification(
    paperclip: Http, company: str, agent: str, project: str
) -> None:
    issue = create_issue(
        paperclip, company, project, f"Fixture operator report for {agent[:8]}"
    )
    path = f"/api/issues/{issue['id']}"
    report = paperclip.expect(
        path,
        {
            "status": "blocked",
            "unblockDescriptor": {
                "owner": {"agentId": agent},
                "action": "Check the fixture mirror.",
            },
        },
        method="PATCH",
    )
    assert report["blockedOwnerNotifiedAt"] is not None
    assert (
        paperclip.expect(path)["blockedOwnerNotifiedAt"]
        == report["blockedOwnerNotifiedAt"]
    )
    print(
        f"Operator report notified the unblock owner at {report['blockedOwnerNotifiedAt']}.",
        flush=True,
    )
