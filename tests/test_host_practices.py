"""Tests for connected-host Campo operating rules, Hermes skills, and delivery timers."""

import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.delivery import reconcile
from control_plane.host import cli, config, practices, render
from control_plane.sandbox import staffing

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("base", ["http://api", "http://api/api", "https://host/proxy"])
@pytest.mark.parametrize("suffix", ["", "/", "//", "////"])
def test_paperclip_shell_instructions(base: str, suffix: str) -> None:
    lead = (REPO_ROOT / "control_plane/sandbox/team-lead.md").read_text(
        encoding="utf-8"
    )
    expected = "https://host/proxy/api" if base.endswith("/proxy") else "http://api/api"
    for instructions in (practices.PAPERCLIP_SKILL_MD, staffing.MANAGER_BRIEF, lead):
        snippet = re.search(r"api=.*?esac", instructions)
        assert snippet is not None
        result = subprocess.run(  # noqa: S603 - repository snippets, no inherited credentials
            ["/bin/sh", "-ec", snippet.group() + '; printf %s "$api/issues/CAM-1"'],
            env={"PAPERCLIP_API_URL": base + suffix},
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.stdout == expected + "/issues/CAM-1"


def test_roundtable_challenger_guidance_is_optional() -> None:
    rules = practices.CHAT_COLLABORATION_RULES.split("[roundtable", 1)[1]
    assert "When possible, choose a challenger from a different model family" in rules
    assert "If only one family is available, proceed with the roundtable" in rules


def test_generated_text_takes_run_id_from_wake_prompt() -> None:
    # Long-lived gateways may not set $PAPERCLIP_RUN_ID, so generated text
    # must point agents at the current turn's wake prompt instead.
    texts = {
        "skill": practices.PAPERCLIP_SKILL_MD,
        "lead brief": practices.ROLE_BRIEFS["lead"],
        "manager brief": staffing.MANAGER_BRIEF,
    }
    for name, text in texts.items():
        assert "wake prompt" in text, name
        assert '"Run ID"' in text, name
        assert "Never reuse a run ID from an earlier turn" in text, name
        assert "X-Paperclip-Run-Id" in text, name
    # The REST example uses a placeholder the agent fills in, not the
    # shell variable.
    assert '-H "X-Paperclip-Run-Id: <run-id-from-wake-prompt>"' in texts["skill"]
    assert "X-Paperclip-Run-Id: $PAPERCLIP_RUN_ID" not in texts["skill"]
    assert "may be unset in a long-lived gateway" in texts["skill"]
    assert "may be unset" in texts["lead brief"]
    docs = " ".join(
        (REPO_ROOT / "docs/host-deployment.md").read_text(encoding="utf-8").split()
    )
    assert 'wake prompt (shown as "Run ID")' in docs
    assert "Never reuse a run ID from an earlier turn" in docs
    # Process-bound CLI uses that set the variable themselves stay.
    assert "set PAPERCLIP_RUN_ID to the current run ID" in staffing.MANAGER_BRIEF


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _host_with_delivery(
    tmp_path: Path, *, runtime: str = "host", include_rules: bool = True
) -> dict[str, Any]:
    env_file = tmp_path / "delivery.env"
    env_file.write_text("PAPERCLIP_API_KEY=tok\nGITHUB_TOKEN=gh\n", encoding="utf-8")
    routing_file = tmp_path / "routing.json"
    routing_file.write_text("{}", encoding="utf-8")
    return {
        "name": "team-vm",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {"port": 3100, "public_url": "http://127.0.0.1:3100"},
        "hermes": {
            "runtime": runtime,
            "executable": "/usr/bin/hermes",
            "include_campo_rules": include_rules,
            "profiles": [
                {
                    "id": "lead",
                    "name": "Lead",
                    "role": "lead",
                    "port": 8642,
                    "model": {"provider": "openai-codex", "name": "gpt-5.4"},
                    "instructions": "Lead the repository team.",
                },
                {
                    "id": "reviewer",
                    "name": "Reviewer",
                    "role": "reviewer",
                    "port": 8643,
                    "model": {
                        "provider": "claude-subscription",
                        "name": "claude-opus-4-6",
                    },
                },
            ],
        },
        "git_provider": {
            "kind": "github",
            "repository": "acme/service",
            "token_env": "GITHUB_TOKEN",
        },
        "delivery": {
            "enabled": True,
            "company_id": "co-1",
            "project_id": "proj-1",
            "reviewer_pool": "reviewer",
            "lead": "lead-1",
            "interval_minutes": 3,
            "sla_hours": 12.0,
            "routing_file": str(routing_file),
            "env_file": str(env_file),
        },
    }


def _assert_person_wait(text: str) -> None:
    assert "POST $api/issues/{issueId}/interactions" in text
    assert "one `ask_user_questions`" in text
    assert 'resolverPolicy: "human_only"' in text
    assert 'continuationPolicy: "wake_assignee"' in text
    assert "Keep the default for peer decisions" in text
    assert (
        'verify any reused pending card has `effectiveResolverPolicy: "human_only"`'
        in text
    )
    assert "yes/no `request_confirmation`" in text
    assert (
        "Continue only if the reused card or creation response shows `effectiveResolverPolicy` is `human_only`"
        in text
    )
    assert "POST $api/issues/{issueId}/interactions/{interactionId}/withdraw" in text
    assert "rather than leaving a non-human-only card pending" in text
    assert "only if `humanResponses` has an `accepted` entry for that card" in text
    assert (
        "A comment, agent acknowledgement, rejection, `interactionOutcomes` entry, "
        "withdrawn or expired card, or merged-PR sweep acceptance is not permission"
        in text
    )
    assert "absent from `humanResponses`" in text
    assert '`interactionOutcomes` with `status: "accepted"`' in text
    assert '"merged_pull_request_sweep"' in text
    assert '"system:pr-merged"' in text
    assert 'requestedByActorType: "system"' in text
    assert 'requestedByActorId: "system:pr-merged"' in text
    assert (
        "After a sweep acceptance, treat the PR as merged and do not ask again" in text
    )
    assert "Paperclip issue feed" in text
    assert "`blocked` with no unblock owner" in text
    assert "only `report_task`, report `blocked` once" in text
    assert "`unblock_action`" in text
    assert (
        "Confirmations default `supersedeOnUserComment` to `false` and stay `pending` on comments"
        in text
    )
    assert "`superseded_by_comment`" in text
    assert "historical and no longer justifies `blocked`" in text
    assert "only for input still needed" in text
    assert (
        "Keep a pending confirmation if the decision is still needed, or withdraw or replace it"
        in text
    )
    assert "Never post or reply" in text
    assert "Never use `resume: true`" in text


def test_render_injects_campo_rules_skills_and_delivery_timer(tmp_path: Path) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _host_with_delivery(tmp_path)))
    unit_dir = tmp_path / "systemd-user"
    rendered = render.render_all(cfg, systemd_dir=unit_dir, repo_root=REPO_ROOT)

    assert rendered["skills_dir"] == str(cfg.state_dir / "skills")
    assert (cfg.state_dir / "skills" / "campo-paperclip" / "SKILL.md").is_file()
    assert (cfg.state_dir / "skills" / "campo-quality" / "SKILL.md").is_file()

    lead_cfg = yaml.safe_load(
        (cfg.state_dir / "hermes" / "lead" / "config.yaml").read_text(encoding="utf-8")
    )
    assert lead_cfg["skills"]["external_dirs"] == [str(cfg.state_dir / "skills")]

    lead_soul = (cfg.state_dir / "hermes" / "lead" / "SOUL.md").read_text(
        encoding="utf-8"
    )
    assert "Lead the repository team." in lead_soul
    assert "Use existing tools before writing custom code" in lead_soul
    assert "Write in plain English" in lead_soul
    assert "Lead responsibilities" in lead_soul
    assert "issue_child_blocked" in lead_soul
    assert "issue_unblock_requested" in lead_soul

    paperclip_skill = (
        cfg.state_dir / "skills" / "campo-paperclip" / "SKILL.md"
    ).read_text(encoding="utf-8")
    assert "docs/delivery.md#share-validation-environments" in paperclip_skill
    assert "docs/external-job-handoffs.md" in paperclip_skill
    assert "external-jobs" in paperclip_skill
    assert "unblockDescriptor" in paperclip_skill

    eng_profile = config.HermesProfile(
        id="eng",
        name="Engineer",
        role="engineer",
        port=8644,
        model=cfg.hermes.profiles[0].model,
    )
    eng_soul = practices.compose_soul(eng_profile, include_campo_rules=True)
    assert "unblockDescriptor" in eng_soul
    assert "parent coordinator" in eng_soul

    rev_soul = (cfg.state_dir / "hermes" / "reviewer" / "SOUL.md").read_text(
        encoding="utf-8"
    )
    assert "Independent review checklist" in rev_soul
    assert "paperclipAskUserQuestions" in rev_soul
    assert "or an action only a person can take" in rev_soul
    assert "on the child task, not the parent" in lead_soul
    assert "Do not comment just to acknowledge" in lead_soul
    for text in (eng_soul, lead_soul, paperclip_skill):
        _assert_person_wait(text)
    assert "standalone audit" in rev_soul
    assert "4. Reuse before custom code:" in rev_soul

    assert rendered["delivery_units"] == [
        "campo-delivery-team-vm.service",
        "campo-delivery-team-vm.timer",
    ]
    svc_text = (unit_dir / "campo-delivery-team-vm.service").read_text(encoding="utf-8")
    assert "control_plane.delivery.reconcile" in svc_text
    assert "--git-provider github" in svc_text
    assert "--repository acme/service" in svc_text
    assert "--company-id co-1" in svc_text
    assert "--project-id proj-1" in svc_text
    assert "--reviewer-pool reviewer" in svc_text

    tmr_text = (unit_dir / "campo-delivery-team-vm.timer").read_text(encoding="utf-8")
    assert "OnUnitActiveSec=3min" in tmr_text
    assert "Unit=campo-delivery-team-vm.service" in tmr_text


def test_render_container_mounts_skills_and_opt_out_skips_rules(tmp_path: Path) -> None:
    cfg_on = config.load(
        _write_yaml(
            tmp_path / "container.yml",
            _host_with_delivery(tmp_path, runtime="container", include_rules=True),
        )
    )
    rendered = render.render_all(
        cfg_on, systemd_dir=tmp_path / "units", repo_root=REPO_ROOT
    )
    h_compose = yaml.safe_load(
        Path(rendered["hermes_compose"]).read_text(encoding="utf-8")
    )
    lead_vols = h_compose["services"]["hermes-lead"]["volumes"]
    assert f"{cfg_on.state_dir / 'skills'}:/opt/campo-skills:ro" in lead_vols
    lead_cfg = yaml.safe_load(
        (cfg_on.state_dir / "hermes" / "lead" / "config.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert lead_cfg["skills"]["external_dirs"] == ["/opt/campo-skills"]

    raw_off = _host_with_delivery(tmp_path, runtime="host", include_rules=False)
    raw_off["state_dir"] = str(tmp_path / "state-off")
    cfg_off = config.load(_write_yaml(tmp_path / "off.yml", raw_off))
    rendered_off = render.render_all(
        cfg_off, systemd_dir=tmp_path / "units-off", repo_root=REPO_ROOT
    )
    assert rendered_off["skills_dir"] is None
    assert not (cfg_off.state_dir / "hermes" / "reviewer" / "SOUL.md").exists()


def test_delivery_validation_and_apply_enables_timer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _host_with_delivery(tmp_path)
    raw["git_provider"] = {"kind": "none"}
    with pytest.raises(ValueError, match=r"requires git_provider\.kind"):
        config.load(_write_yaml(tmp_path / "bad-gp.yml", raw))

    raw2 = _host_with_delivery(tmp_path)
    raw2["delivery"]["interval_minutes"] = 0
    with pytest.raises(ValueError, match="interval_minutes"):
        config.load(_write_yaml(tmp_path / "bad-int.yml", raw2))

    cfg = config.load(
        _write_yaml(
            tmp_path / "ok.yml", _host_with_delivery(tmp_path, runtime="container")
        )
    )
    rendered = render.render_all(
        cfg, systemd_dir=tmp_path / "units", repo_root=REPO_ROOT
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli, "_systemd_user_linger", lambda: (True, "Linger=yes"))
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, check=False: calls.append(list(cmd))
    )
    cli._apply_live(cfg, rendered)  # pylint: disable=protected-access
    assert ["/usr/bin/systemctl", "--user", "daemon-reload"] in calls
    assert [
        "/usr/bin/systemctl",
        "--user",
        "enable",
        "--now",
        "campo-delivery-team-vm.timer",
    ] in calls


def test_delivery_service_execstart_flags_accepted_by_reconcile_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _host_with_delivery(tmp_path)))
    unit_dir = tmp_path / "units"
    render.render_all(cfg, systemd_dir=unit_dir, repo_root=REPO_ROOT)
    svc_text = (unit_dir / "campo-delivery-team-vm.service").read_text(encoding="utf-8")
    exec_line = next(
        line for line in svc_text.splitlines() if line.startswith("ExecStart=")
    )
    argv = shlex.split(exec_line.removeprefix("ExecStart="))
    assert argv[1:3] == ["-m", "control_plane.delivery.reconcile"]
    cli_flags = argv[3:]

    captured: dict[str, Any] = {}
    monkeypatch.setattr(sys, "argv", ["reconcile", *cli_flags])
    monkeypatch.setattr(
        reconcile,
        "provider_from_cli",
        lambda kind, git_url=None, *, token_file=None: (
            captured.update(kind=kind, git_url=git_url, token_file=token_file)
            or object()
        ),
    )
    monkeypatch.setattr(
        reconcile,
        "paperclip_from_env",
        lambda: (
            lambda path, _body=None, _method=None: (
                {"draining": False} if path.endswith("/task-drain") else []
            )
        ),
    )
    monkeypatch.setattr(reconcile, "route_phase", lambda _pc, _t, _p: {})
    monkeypatch.setattr(reconcile, "roster_for", lambda _pc, _t, _p: None)

    def _capture_reconcile(
        _forge: Any, _pc: Any, target: reconcile.Target
    ) -> dict[str, str]:
        captured["target"] = target
        return {}

    monkeypatch.setattr(reconcile, "reconcile", _capture_reconcile)
    reconcile.main()

    assert captured["kind"] == "github"
    assert captured["git_url"] == "https://api.github.com"
    target: reconcile.Target = captured["target"]
    assert target.slug == "acme/service"
    assert target.company_id == "co-1"
    assert target.project_id == "proj-1"
    assert target.reviewer_pool == "reviewer"
    assert target.lead == "lead-1"
    assert target.sla_hours == 12.0


def test_compose_soul_distinguishes_handoffs_from_debates(tmp_path: Path) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _host_with_delivery(tmp_path)))
    lead = cfg.hermes.profiles[0]

    soul = practices.compose_soul(lead, include_campo_rules=True)
    assert "Operational handoffs vs. strategy and design debates" in soul
    assert "challenge assumptions before agreeing" in soul
    assert "do not post pure agreement" in soul
    assert "Keep minority views, open hypotheses" in soul
    assert "mention them explicitly with `@**Name**`" in soul
    assert "stay within the rolling per-topic handoff limit" in soul

    plain_soul = practices.compose_soul(lead, include_campo_rules=False)
    assert "Operational handoffs vs. strategy and design debates" not in plain_soul
    assert "challenge assumptions before agreeing" not in plain_soul


def test_azure_pipelines_callback_example_keeps_tokens_in_env() -> None:
    recipe = (
        REPO_ROOT / "examples" / "host" / "external-job-callback-azure-pipelines.yml"
    )
    raw = recipe.read_text(encoding="utf-8")
    data = yaml.safe_load(raw)
    step = data["steps"][0]
    assert step["condition"] == "always()"
    assert step["continueOnError"] is True
    env = step["env"]
    url_var = "PAPERCLIP_CALLBACK_URL"
    tok_var = "PAPERCLIP_CALLBACK_" + "TOKEN"
    assert env[url_var] == f"$({url_var})"
    assert env[tok_var] == f"$({tok_var})"
    script = step["bash"]
    assert "urllib.request" in script
    assert "curl " not in script
    assert 'startswith("$(")' in script
    assert '("http", "https")' in script
    assert "Authorization" in script
    assert f"$({tok_var})" not in script
