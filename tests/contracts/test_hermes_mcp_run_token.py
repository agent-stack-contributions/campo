"""Can Hermes attach a per-run token to MCP calls without two runs sharing one?

GH #334, slice 1 (CAM-1854). The server here behaves like Paperclip's MCP gateway: it
refuses every POST without a valid run token, so tools cannot be listed without one.

Result: yes, with one Streamable HTTP connection per run. One shared connection per server
does not work: it can only be opened and listed with some run's token. The pinned Hermes
does not do this itself. ``hermes_mcp_run_token_prototype.py`` hooks it in, in this test
only.

Which token each request carries:

- A server with ``run_token`` is not contacted at gateway start or between runs.
- ``initialize``, ``notifications/*``, ``tools/list``, ``ping``, ``tools/call``, retries
  and reconnects: the token of the run that owns the connection. Never another run's, and
  never a profile key. A request after the run has ended is not sent.
- The HEAD and GET preflight: none.
- A run without a token gets no connection and none of the server's tools.

Hermes sends no keepalive while a call is in flight. A server that answers ``ping`` with
"method not found", as the gateway does, is kept alive with ``tools/list``.

What the slice 2 patch must change in Hermes:

1. Connect each ``run_token`` server per run, in a registry scope of its own, and close it
   when the run ends. Hermes keys connections by scope but lends an identical one to a
   second scope (``test_a_shared_connection_lends_one_runs_token_to_another``), so the
   patch must never share them. The prototype does it with a marker header it strips.
2. Remove any configured ``Authorization`` header from every request, including the HEAD
   preflight, which has its own HTTP client and otherwise sends the profile key.
3. Fail at once on 401 or 403 at connect. Today an expired token is tried again after
   waits of 1, 2 and 4 seconds, and over SSE, before the run fails.
4. Say what failed. A run refused at connect reads ``failed`` with the reason in
   ``output`` and no ``error``. After a gateway kill the run reads ``unknown``, and after
   a polite stop ``cancelled``, both with no text; the call is not sent again. A stopped
   run's tool result says "user sent a new message".
5. Drop everything a run's scope leaves behind, including what it borrowed from shared
   servers. The prototype reaches into private ledgers for this.
6. Refuse ``run_token`` on what is not covered here: SSE, stdio, OAuth servers, and the
   resource and prompt utilities.

Not tried: runs started by cron, delegation or chat completions, a ``run_token`` server
that is down for another reason than its token, more than two runs at once, and the real
Paperclip gateway.
"""

import json
from pathlib import Path
from typing import Any

from tests.conftest import Hermetic
from tests.contracts.test_hermes_runs import patched, source

__all__ = ["source"]

PROBE = Path(__file__).with_name("hermes_mcp_run_token_probe.py")
PREFIX = "Bearer dummy-run-token-"
# The token each run was admitted with, by the tag its tool call sends.
TOKEN_OF = {
    **{t: t for t in ("e", "f", "g", "s1", "s2", "hold-t", "hold-r")},
    "hold-b": "b",
    "revoke": "v",
    "hold-a": "a",
    "hold-d": "d",
    "drop-c": "c",
    "drop-read": "p",
}


def probe(hermetic: Hermetic, source: Path, mode: str, timeout: int) -> Any:
    target = patched(hermetic, source, "baseline")
    result = hermetic.run(
        [str(source / ".venv/bin/python"), "-I", "-B", str(PROBE), mode, str(target)],
        env={"HERMES_HOME": str(hermetic.root / "home")},
        timeout=timeout,
    )
    assert result.returncode == 0, result.stderr[-8000:]
    return json.loads(result.stdout)


def test_each_run_uses_only_its_own_token(hermetic: Hermetic, source: Path) -> None:
    # Hang guard above the probe's own limits: three gateway starts and about twenty
    # runs took about 90 s. Measure with --durations=1 before changing it.
    seen = probe(hermetic, source, "gateway", 300)

    # Nothing connects outside a run.
    assert seen["before_any_run"] == 0
    assert seen["while_idle"] == 0
    # The HEAD and first GET preflight carry nothing. Every POST carries a run's token.
    requests = seen["requests"]
    posts = [r for r in requests if r["method"] not in {"HEAD", "GET", "DELETE"}]
    assert {r["method"] for r in posts} == {
        "initialize",
        "notifications/initialized",
        "notifications/cancelled",
        "tools/list",
        "tools/call",
        "ping",
    }
    assert [r for r in posts if not (r["auth"] or "").startswith(PREFIX)] == []
    assert [r for r in requests if r["method"] == "HEAD" and r["auth"]] == []
    # Never the profile key, and the per-run marker never leaves Hermes.
    assert [r for r in requests if "profile" in str(r["auth"]) or r["marker"]] == []
    assert [r for r in requests if "plain" in str(r["auth"])] == []
    for r in (r for r in requests if r["method"] == "tools/call"):
        assert r["auth"] == PREFIX + TOKEN_OF[r["tag"]], r
    # The ordinary server keeps its profile key and never sees a run token.
    assert {r["auth"] for r in seen["plain_requests"]} == {
        "Bearer dummy-plain-server-key"
    }

    # No token entry survives its run, overlapping or refused at connect.
    assert seen["leases_after_overlap"] == [1, 0]
    assert seen["leases_after_rejected"] == [0, 0, 0]

    # Both calls are open at once. B's connection outlives A, and A's token does not.
    assert seen["overlap"] == {
        "status": ["completed", "completed"],
        "a": [PREFIX + "a"],
        "b": [PREFIX + "b"],
        "a_after_end": 0,
    }

    # A lost session: a write is not sent again, a read is, with the same token.
    assert seen["initializations"] == 2
    assert seen["reconnect"]["calls"] == [PREFIX + "c"]
    assert "outcome is UNKNOWN" in seen["reconnect"]["result"]
    assert seen["read_retry"]["calls"] == [PREFIX + "p"] * 2
    assert "echo drop-read" in seen["read_retry"]["result"]

    first, second, third = seen["session"]
    assert first["calls"] == [PREFIX + "s1"]
    assert second["calls"] == [PREFIX + "s2"]
    assert third["calls"] == []
    assert seen["no_credentials"]["calls"] == []
    assert seen["no_credentials"]["tools"] == ["mcp__plain__note"]
    assert "noted" in seen["plain"]["result"]

    assert seen["cancel"] == {"http": 200, "status": "cancelled"}
    (cancelled,) = seen["transcripts"]["hold-d"]
    assert "MCP call interrupted" in cancelled
    assert seen["after_cancel"]["calls"] == [PREFIX + "e"]

    # Revoked during a run: the call says so. Expired at its start: the run fails.
    assert "expired or was revoked" in seen["revoked"]["result"]
    for expired in seen["expired"]:
        assert expired["status"] == "failed"
        assert expired["calls"] == []
        assert "expired or was revoked" in expired["output"]
    # One run's rejections do not block the next run.
    assert seen["after_expired"]["calls"] == [PREFIX + "f"]

    # Gap for slice 2: no error text after a restart, and no replay.
    assert seen["terminate"] == {
        "status": "cancelled",
        "error": None,
        "calls": [PREFIX + "hold-t"],
    }
    assert seen["kill"] == {
        "status": "unknown",
        "error": None,
        "calls": [PREFIX + "hold-r"],
    }
    assert seen["after_restart"]["calls"] == [PREFIX + "g"]

    assert seen["token_in_files"] == []
    assert seen["token_in_prompts"] is False
    # The scan can find things, and it covered the stores and the verbose log.
    assert seen["profile_key_in_config"] is True
    assert seen["debug_logged"] is True
    assert {"config.yaml", "state.db", "gateway.log"} <= set(seen["files_scanned"])


def test_a_shared_connection_lends_one_runs_token_to_another(
    hermetic: Hermetic, source: Path
) -> None:
    # The control for the test above: without the per-run marker, B's call leaks.
    #
    # 120 s only stops a hang: one gateway start and two runs, 13 s when measured.
    # It is four times the 30 s limit on a single step (EVENT_LIMIT in the probe), so
    # one stuck step fails by name before this limit is reached.
    #
    # Shorter limits, here and for the drain settings in the probe:
    # - This one below the runtime raises TimeoutExpired; it cannot pass falsely.
    # - A drain of 0 interrupts a held call at once. The checks still pass, but no
    #   longer cover a stop that waits for an open run first. Without both settings,
    #   the gateway takes about 30 s to exit and the test above times out.
    #
    # To check under load, start three busy loops per core, then run this file with
    # ``--durations=0``. The 30 s event limit is what gives way first.
    seen = probe(hermetic, source, "shared", 120)
    assert seen["overlap"]["b"] == [PREFIX + "a"]


def test_the_token_registry_drains_when_a_step_fails(
    hermetic: Hermetic, source: Path
) -> None:
    seen = probe(hermetic, source, "faults", 60)
    for step, outcome in seen.items():
        assert outcome["raised"] == "injected", step
        assert outcome["left"] == 0, step
    # The entry was there to be removed.
    assert [seen[step]["held"] for step in ("run", "shutdown", "forget")] == [[1]] * 3
