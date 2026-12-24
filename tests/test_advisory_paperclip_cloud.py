"""Scorecard from Paperclip Cloud and GitHub: no Campo labels, one shared Git account."""

from datetime import datetime

import pytest

import control_plane.advisory.collect as collect
from control_plane.advisory import paperclip_evidence
from control_plane.advisory.scorecard import aggregate

NOW = datetime.fromisoformat("2026-12-20T00:00:00Z")
REPO = "example/app"
LEAD, ENGINEER, REVIEWER = (
    f"00000000-0000-4000-8000-00000000000{digit}" for digit in "123"
)
URL = f"https://github.com/{REPO}/pull/7"


def agent(agent_id, name, role, model="claude-opus-5-6"):
    # Paperclip Cloud agents have no Campo metadata.
    return {
        "id": agent_id,
        "name": name,
        "role": role,
        "metadata": None,
        "adapterConfig": {"model": model},
    }


def run(run_id, agent_id, issue_id, billing="subscription_included"):
    return {
        "id": run_id,
        "agentId": agent_id,
        "issueId": issue_id,
        "status": "succeeded",
        "createdAt": "2026-12-10T10:00:00Z",
        "costUsd": 1.25,  # an estimate, even for a subscription
        "usageJson": {"model": "claude-sonnet-5-6", "billingType": billing},
    }


def decision(number, outcome, at, agent_id=REVIEWER):
    state = {"lastDecisionId": f"decision-{number}", "lastDecisionOutcome": outcome}
    return {"agentId": agent_id, "createdAt": at, "details": {"executionState": state}}


def issue(issue_id, status="done"):
    return {"id": issue_id, "identifier": issue_id.upper(), "status": status}


class Cloud:
    """Answers the paths the collector reads, with paging like Paperclip's."""

    def __init__(self):
        self.agents = [
            agent(LEAD, "Lead", "ceo"),
            agent(ENGINEER, "Engineer", "engineer"),
            agent(REVIEWER, "Reviewer", "qa"),
        ]
        self.issues = [issue("app-1"), issue("app-2")]
        self.runs = [run("r-1", LEAD, "app-1"), run("r-2", ENGINEER, "app-2")]
        self.offset_for_runs = True
        product = {
            "type": "pull_request",
            "url": URL,
            "createdByRunId": "r-2",
            "createdAt": "2026-12-10T10:30:00Z",
        }
        lead_comment = {
            "body": f"Started {URL}",
            "authorAgentId": LEAD,
            "createdAt": "2026-12-10T09:00:00Z",
        }
        self.parts = {
            "app-1/comments": [lead_comment],
            "app-2/work-products": [product],
            "app-2/activity": [
                # Later updates repeat the last decision; it still counts once.
                decision(2, "approved", "2026-12-11T12:00:00Z", LEAD),
                decision(2, "approved", "2026-12-11T11:00:00Z"),
                decision(1, "changes_requested", "2026-12-11T10:00:00Z"),
            ],
        }

    def call(self, path):
        path, _, query = path.partition("?")
        options = dict(pair.split("=") for pair in query.split("&") if pair)
        start = int(options.get("offset", 0))
        end = start + int(options.get("limit", 100))
        if path.endswith("/agents"):
            return self.agents
        if path.endswith("/issues"):
            rows = [i for i in self.issues if i["status"] == options["status"]]
            return rows[start:end]
        if path.endswith("/heartbeat-runs"):
            return self.runs[start:end] if self.offset_for_runs else self.runs[:1000]
        return self.parts.get(path.removeprefix("/api/issues/"), [])


class GitHub:
    check = "success"

    def get_pull(self, _owner, _name, number):
        return {
            "number": number,
            "user": {"login": "shared-account"},
            "created_at": "2026-12-10T10:30:00Z",
            "merged": True,
            "merged_at": "2026-12-11T13:00:00Z",
            "state": "closed",
            "head": {"sha": "head"},
            "base": {"sha": "base"},
        }

    def list_reviews(self, _owner, _name, _number):
        return []

    def get_combined_status(self, _owner, _name, sha):
        state = self.check if sha == "head" else "success"
        row = {"context": "test", "status": state, "created_at": "2026-12-11T09:00:00Z"}
        return {"statuses": [row]}


@pytest.fixture(name="cloud")
def _cloud(monkeypatch):
    cloud = Cloud()
    monkeypatch.setattr(
        "control_plane.clients.paperclip.PaperclipClient", lambda *_a, **_k: cloud
    )
    monkeypatch.setattr(
        "control_plane.git_provider.create_provider", lambda *_a, **_k: GitHub()
    )
    return cloud


def bundles():
    settings = collect.LiveSettings(
        "https://paperclip.invalid", "p", "co", REPO, "https://git.invalid", "g",
        git_provider="github",
    )  # fmt: skip
    return collect.collect_bundles(
        collect.with_check_name(collect.live_readers(settings), "test")
    )


def rows(view="by_identity"):
    return {row["name"]: row for row in aggregate(bundles(), as_of=NOW)[view]}


@pytest.mark.usefixtures("cloud")
def test_credits_the_agent_whose_run_registered_the_pull_request():
    report = rows()
    assert report["Engineer"]["delivered"] == 1
    # The lead named the pull request first but didn't write it.
    assert report["Lead"]["delivered"] == 0
    assert "shared-account" not in report


@pytest.mark.usefixtures("cloud")
def test_counts_review_decisions_made_in_paperclip():
    engineer = rows()["Engineer"]
    assert engineer["accepted"] == 0  # the first review asked for changes
    assert engineer["review_rounds"]["mean"] == 2


def test_first_pass_approval_is_accepted_unless_the_projects_check_failed(
    cloud, monkeypatch
):
    approval = decision(1, "approved", "2026-12-11T10:00:00Z")
    cloud.parts["app-2/activity"] = [approval]
    assert rows()["Engineer"]["accepted"] == 1
    monkeypatch.setattr(GitHub, "check", "failure")
    assert rows()["Engineer"]["accepted"] == 0


def test_authors_own_approval_does_not_count(cloud):
    own = decision(1, "approved", "2026-12-11T10:00:00Z", ENGINEER)
    cloud.parts["app-2/activity"] = [own]
    engineer = rows()["Engineer"]
    assert engineer["accepted"] == 0
    assert engineer["review_rounds"]["tasks_measured"] == 0


def test_without_a_registered_pull_request_the_first_agent_to_name_it_is_the_author(
    cloud,
):
    cloud.parts = {
        "app-1/comments": [
            {"body": "Merged PR #7", "authorAgentId": LEAD, "createdAt": "2026-12-12"}
        ],
        "app-2/comments": [
            {"body": f"Opened {URL}", "authorAgentId": ENGINEER, "createdAt": "2026-12-10"}
        ],
    }  # fmt: skip
    report = rows()
    assert (report["Engineer"]["delivered"], report["Lead"]["delivered"]) == (1, 0)


def test_another_tasks_agent_is_not_the_author_when_the_run_is_missing(cloud):
    # The run is gone, for example because Paperclip returned only the newest ones.
    cloud.runs = [run("r-1", LEAD, "app-1")]
    report = rows()
    assert report["Lead"]["delivered"] == 0
    owner = next(bundle for bundle in bundles() if "pull" in bundle)
    assert owner["issue"]["identifier"] == "APP-2"
    assert owner["pull"]["user"]["login"] == "shared-account"


def test_a_persons_approval_counts(cloud):
    approval = decision(1, "approved", "2026-12-11T10:00:00Z", None)
    cloud.parts["app-2/activity"] = [approval]
    assert rows()["Engineer"]["accepted"] == 1


def test_ignores_pull_requests_of_other_repositories(cloud):
    cloud.parts = {
        "app-2/work-products": [
            {"type": "pull_request", "url": "https://github.com/example/app2/pull/7"}
        ]
    }
    assert all("pull" not in bundle for bundle in bundles())


@pytest.mark.usefixtures("cloud")
def test_delivery_counts_for_the_model_that_ran_not_todays_setting():
    models = rows("by_model")
    assert models["claude-sonnet-5-6"]["delivered"] == 1
    assert "claude-opus-5-6" not in models


@pytest.mark.parametrize(
    ("billing", "spent"),
    [
        ("subscription_included", None),
        ("subscription_overage", "1.25"),
        ("metered_api", "1.25"),
    ],
)
def test_subscription_estimates_are_not_spending(cloud, billing, spent):
    cloud.runs = [run("r-2", ENGINEER, "app-2", billing)]
    assert rows()["Engineer"]["marginal_cost_usd"] == spent


def test_campo_labels_win_over_paperclips_own_fields():
    labelled = agent(ENGINEER, "Engineer", "engineer") | {
        "metadata": {"campoIdentity": "nora", "campoRole": "qa", "campoModel": "m"}
    }
    assert paperclip_evidence.labels(labelled) == {
        "campoIdentity": "nora",
        "campoRole": "qa",
        "campoModel": "m",
        "campoSeniority": None,
    }


def test_reads_every_page_of_tasks_and_runs(cloud, capsys):
    cloud.issues = [issue(f"app-{n}") for n in range(250)]
    cloud.runs = [run(f"r-{n}", ENGINEER, f"app-{n % 250}") for n in range(2300)]
    collected = bundles()
    assert len(collected) == 250
    assert sum(len(bundle["runs"]) for bundle in collected) == 2300
    assert capsys.readouterr().err == ""


def test_warns_when_paperclip_cannot_return_older_runs(cloud, capsys):
    cloud.offset_for_runs = False
    cloud.runs = [run(f"r-{n}", ENGINEER, "app-2") for n in range(1200)]
    assert sum(len(bundle["runs"]) for bundle in bundles()) == 1000
    assert "newest 1000 runs" in capsys.readouterr().err
