"""Check that one run's credentials reach its child processes and nothing later."""

import hashlib
import json
from pathlib import Path

import pytest

from tests.conftest import Hermetic
from tests.contracts.test_hermes_runs import patched, source

__all__ = ["source"]

PROBE = Path(__file__).with_name("hermes_run_credentials_probe.py")
GATEWAY_PROBE = PROBE.with_name("hermes_run_credentials_gateway_probe.py")


@pytest.mark.parametrize("variant", ["baseline", "managed"])
def test_run_credentials_stay_with_their_run(
    hermetic: Hermetic, source: Path, variant: str
) -> None:
    target = patched(hermetic, source, variant)
    result = hermetic.run(
        [str(source / ".venv/bin/python"), "-I", "-B", str(PROBE), str(target)],
        env={"HERMES_HOME": str(hermetic.root / "home")},
        # Bounds the whole probe process (Hermes imports, child shells and the
        # admission cases) so a hang fails here. It took about 3 s on a worker.
        # A shorter limit risks false failures on a cold or loaded check lane.
        # Before changing it, measure with `pytest --durations=0` on that lane.
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout)
    run = {
        "PAPERCLIP_RUN_ID": "pc-run",
        "PAPERCLIP_TASK_ID": None,
        "PAPERCLIP_API_KEY": "token-dummy",
    }
    assert seen["advertised"] is True
    assert seen["foreground"] == seen["background"] == run
    assert seen["not_saved"] == []
    assert seen["outside"]["PAPERCLIP_API_KEY"] == "profile-dummy"
    assert seen["outside"]["PAPERCLIP_RUN_ID"] is None
    assert seen["lost"] == seen["forgotten"] == "run_credentials_unavailable"
    assert "a b" not in seen["bad"]

    codex = seen["codex"]
    assert codex["ensure_unbound"] == {
        "closed": 0,
        "recreated": 0,
        "resume_thread_id": None,
    }
    assert codex["ensure_bound"] == {
        "closed": 1,
        "recreated": 1,
        "resume_thread_id": "stored-thread",
    }
    assert codex["close_on_exit"] == {
        "decorated": True,
        "error": "boom",
        "closed": 1,
        "prompt_after": None,
    }
    assert codex["spawn_unbound"] == {
        "env": {
            "PAPERCLIP_RUN_ID": None,
            "PAPERCLIP_TASK_ID": "stale",
            "PAPERCLIP_API_KEY": "profile-dummy",
        },
        "snapshot_disabled": False,
    }
    assert codex["spawn_bound"] == {
        "env": run,
        "snapshot_disabled": True,
    }

    refusals = seen["refusals"]
    assert refusals["non_local_terminal"] == "run_credentials_need_local_terminal"
    assert refusals["managed_worker"] == "run_credentials_unsupported"
    assert refusals["missing_authority"]["http"] == 400
    assert (
        refusals["missing_authority"]["body"]["error"]["code"]
        == "run_credentials_unsupported"
    )
    assert refusals["bot_chat_with_creds"] == {"http": 202, "calls": 0}
    assert refusals["bot_chat_without_creds"] == {"http": 202, "calls": 1}

    replies = seen["admissions"]
    first = replies["first"]
    assert first["http"] == 202
    for case in ("exact", "new_token"):
        assert replies[case]["http"] == 202
        assert replies[case]["run_id"] == first["run_id"]
    for case in ("other_run", "other_task", "dropped", "added"):
        assert replies[case]["http"] == 409, case
    assert replies["unknown"]["http"] == 503
    assert replies["unknown_held"] is False
    assert replies["unknown_retry"]["status"] == "failed"
    assert replies["unknown_admissions"] == 1
    assert replies["committed"]["http"] == 202
    assert replies["committed_held"] is True
    assert replies["committed_retry"]["run_id"] == replies["committed"]["run_id"]
    assert replies["committed_admissions"] == 1
    # A cancelled request leaves no token, and its retry admits nothing more.
    for case in ("cancel_admission", "cancel_lookup"):
        reply = replies[case]
        assert reply["raised"] is True, case
        assert reply["held"] == 0, case
        assert reply["retry"]["run_id"] == reply["first_run"], case
        assert reply["retry"]["status"] == "failed", case
        assert reply["admissions"] == 1, case


def test_cancelled_request_on_a_real_gateway(hermetic: Hermetic, source: Path) -> None:
    target = patched(hermetic, source, "baseline")
    result = hermetic.run(
        [str(source / ".venv/bin/python"), "-I", "-B", str(GATEWAY_PROBE), str(target)],
        env={"HERMES_HOME": str(hermetic.root / "home")},
        # Hang guard above the probe's own limits: one gateway start and five run
        # requests (two running a terminal command) took ~15 s. A slower worker
        # than this allows fails here. Measure with --durations=1 before changing it.
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "advertised": True,
        "control": "completed",
        "control_asked_model": True,
        "tool_with_status": "completed",
        "tool_with_env": {
            "run": "pc-live",
            "task": "task-live",
            "key_sha256": hashlib.sha256(b"dummy-live-tool-token").hexdigest(),
        },
        "tool_without_status": "completed",
        "tool_without_env": {
            "run": None,
            "task": None,
            "key_sha256": None,
        },
        # Cancelled with the write still waiting; it commits afterwards, once,
        # and the turn is refused because the values are gone.
        "admitted_before_cancel": 0,
        "admissions": [["terminal", "failed"]],
        "cancelled_asked_model": False,
        "retry_http": 202,
        "retry_same_run": True,
        "retry_status": "failed",
        "token_saved_in": [],
    }
