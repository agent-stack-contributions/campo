"""The guest side of the hold on new runs during an update."""

import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from control_plane.delivery import merge, reconcile
from control_plane.sandbox import drain_guest_common, held_runs, hold_guest

HOUR_MS = 60 * 60 * 1000


class Server(drain_guest_common.Paperclip):
    """Paperclip's drain, live runs and a clock the tests can move."""

    def __init__(self, runs=(), *, active=0, supported=True):
        super().__init__(0, 0)
        self.runs = list(runs)
        self.active = active
        self.supported = supported
        self.now = 0
        self.expires: int | None = 0
        self.draining = False

    def call(self, path, body=None, *, method=None):
        if path == "/api/companies":
            return [{"id": "c"}]
        if path.endswith("/live-runs"):
            return self.runs[:50]
        assert path == hold_guest.DRAIN
        if method == "DELETE":
            self.draining = False
        elif body is not None:
            ttl = body["ttlMs"]
            self.draining = True
            self.expires = None if ttl is None else self.now + ttl
        held = self.draining and (self.expires is None or self.now < self.expires)
        status = {"draining": held, "activeRuns": self.active, "pendingWakes": 0}
        if self.supported:
            status |= {"saved": held, "expiresAt": self.expires}
        return status


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    fake = SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)
    monkeypatch.setattr(hold_guest, "time", fake)
    monkeypatch.setattr(hold_guest, "timer_pass_running", lambda: False)


def queued(count):
    return [{"id": f"run-{n}", "status": "queued"} for n in range(count)]


@pytest.mark.parametrize("count", [1, 51])
def test_queued_runs_wait_under_the_hold(count):
    server = Server(queued(count))

    hold_guest.hold(server, 60, 60, lambda: None)

    assert server.draining


class MalformedConfirmation(Server):
    def call(self, path, body=None, *, method=None):
        status = super().call(path, body, method=method)
        if self.draining and body is None and path == hold_guest.DRAIN:
            status["saved"] = "false"
        return status


def test_unconfirmed_hold_keeps_queued_runs_visible():
    server = MalformedConfirmation()
    server.call(hold_guest.DRAIN, {"ttlMs": None})
    assert held_runs.held_drain(Mock(wraps=server)) is None
    assert drain_guest_common.held_drain(server) is None


def test_force_releases_an_unconfirmed_hold():
    server = MalformedConfirmation()
    with pytest.raises(drain_guest_common.DrainError, match="did not confirm"):
        hold_guest.hold(server, -1, 0, lambda: None)
    assert server.expires == hold_guest.HOLD_LIMIT_MS
    assert not server.draining


def test_seal_refuses_an_unconfirmed_hold():
    server = MalformedConfirmation()
    with pytest.raises(drain_guest_common.DrainError, match="did not confirm"):
        hold_guest.seal(server)
    assert server.expires is None


def test_a_running_run_hidden_behind_a_long_queue_refuses_and_releases():
    server = Server(queued(51), active=1)

    with pytest.raises(drain_guest_common.DrainError, match="did not drain"):
        hold_guest.hold(server, 60, 60, lambda: None)

    assert not server.draining


@pytest.mark.parametrize("failure", [SystemExit("paused"), KeyboardInterrupt()])
def test_a_failed_agent_check_ends_the_hold(failure):
    server = Server()

    def check():
        raise failure

    with pytest.raises(type(failure)):
        hold_guest.hold(server, 60, 60, check)

    assert not server.draining


def test_a_delivery_pass_already_running_is_waited_for(monkeypatch):
    passes = [True, True, False]
    monkeypatch.setattr(hold_guest, "timer_pass_running", lambda: passes.pop(0))

    hold_guest.hold(Server(), 60, 60, lambda: None)

    assert not passes


def test_a_server_that_cannot_keep_a_hold_says_so():
    server = Server(supported=False)

    with pytest.raises(SystemExit) as stopped:
        hold_guest.hold(server, 60, 60, lambda: None)

    assert stopped.value.code == hold_guest.NO_HOLD_EXIT
    assert not server.draining


def test_an_unsealed_hold_ends_by_itself_and_a_sealed_one_does_not():
    server = Server()
    hold_guest.hold(server, 60, 60, lambda: None)
    server.now = 3 * HOUR_MS
    assert not server.call(hold_guest.DRAIN)["draining"]

    hold_guest.hold(server, 60, 60, lambda: None)
    hold_guest.seal(server)
    server.now += 3 * HOUR_MS

    assert server.call(hold_guest.DRAIN)["draining"]
    hold_guest.release(server)
    assert not server.call(hold_guest.DRAIN)["draining"]


class Delivery:
    def __init__(self, draining):
        self.draining = draining
        self.calls: list[str] = []

    def __call__(self, path, body=None, method=None):
        self.calls.append(path)
        if isinstance(self.draining, Exception):
            raise self.draining
        return {"draining": self.draining}


def pass_argv(module):
    argv = [module.__name__, "--repository", "o/r", "--company-id", "c"]
    argv += ["--project-id", "p"]
    if module is merge:
        return [*argv, "--lead", "a", "--git-url", "http://forge"]
    return [*argv, "--reviewer-pool", "reviewer"]


@pytest.mark.parametrize("module", [merge, reconcile])
@pytest.mark.parametrize("draining", [True, RuntimeError("Paperclip is down")])
def test_no_delivery_pass_works_while_runs_are_held(monkeypatch, module, draining):
    # Each pass is a new process, as after a reboot: it asks Paperclip every time.
    paperclip = Delivery(draining)
    monkeypatch.setattr(sys, "argv", pass_argv(module))
    monkeypatch.setenv("CAMPO_MERGE_TOKEN", "fake")
    monkeypatch.setattr(module, "paperclip_from_env", lambda: paperclip)
    if module is reconcile:
        monkeypatch.setattr(module, "provider_from_cli", lambda *_a, **_k: None)

    with pytest.raises(SystemExit) as stopped:
        module.main()

    assert stopped.value.code == 0
    assert paperclip.calls == [hold_guest.DRAIN]


def test_delivery_passes_work_again_after_release(monkeypatch):
    paperclip = Delivery(False)
    monkeypatch.setattr(sys, "argv", pass_argv(merge))
    monkeypatch.setenv("CAMPO_MERGE_TOKEN", "fake")
    monkeypatch.setattr(merge, "paperclip_from_env", lambda: paperclip)
    monkeypatch.setattr(merge, "run", lambda *_a, **_k: {})

    merge.main()

    assert paperclip.calls == [hold_guest.DRAIN]


def test_hold_nonzero_timeout_enforces_deadline(monkeypatch):
    from typing import Any

    from control_plane.sandbox.drain_guest_common import DrainError

    clock = {"now": 0.0}
    monkeypatch.setattr(
        hold_guest,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock["now"],
            sleep=lambda s: clock.__setitem__("now", clock["now"] + s),
        ),
    )
    monkeypatch.setattr(hold_guest, "timer_pass_running", lambda: False)

    class DeadlineServer:
        def __init__(self, deadline):
            self.deadline = deadline
            self.held = False

        def call(self, path, body=None, *, method=None):
            # Like Paperclip.call: no request, DELETE included, after the deadline.
            if self.deadline - clock["now"] <= 0:
                raise TimeoutError
            if path == hold_guest.DRAIN:
                if body is not None:
                    self.held = True
                elif method == "DELETE":
                    self.held = False
                return {
                    "draining": self.held,
                    "saved": self.held,
                    "activeRuns": 1,
                    "pendingWakes": 0,
                }
            if path == "/api/companies":
                return [{"id": "c"}]
            return [{"id": "busy", "status": "running"}]

    server: Any = DeadlineServer(deadline=3.0)
    with pytest.raises(DrainError, match="did not drain within 3 seconds"):
        hold_guest.hold(server, 3, 3.0, lambda: None)
    assert not server.held


def test_hold_maps_in_call_deadline_timeout_to_drain_error(monkeypatch):
    from typing import Any

    from control_plane.sandbox.drain_guest_common import DrainError

    clock = {"now": 0.0}
    monkeypatch.setattr(
        hold_guest,
        "time",
        SimpleNamespace(monotonic=lambda: clock["now"], sleep=lambda _s: None),
    )
    monkeypatch.setattr(hold_guest, "timer_pass_running", lambda: False)

    class MidCallTimeoutServer:
        def __init__(self):
            self.deadline = 5.0
            self.held = False
            self.calls = 0

        def call(self, path, body=None, *, method=None):
            self.calls += 1
            if path == hold_guest.DRAIN:
                if body is not None:
                    self.held = True
                elif method == "DELETE":
                    self.held = False
                elif self.calls >= 4:
                    clock["now"] = 5.0
                    raise TimeoutError
                return {
                    "draining": self.held,
                    "saved": self.held,
                    "activeRuns": 1,
                    "pendingWakes": 0,
                }
            return [{"id": "c"}] if path == "/api/companies" else []

    server: Any = MidCallTimeoutServer()
    with pytest.raises(DrainError, match="did not drain within 5 seconds"):
        hold_guest.hold(server, 5, 5.0, lambda: None)
    assert not server.held


def test_hold_reraises_timeout_before_deadline(monkeypatch):
    from typing import Any

    clock = {"now": 0.0}
    monkeypatch.setattr(
        hold_guest,
        "time",
        SimpleNamespace(monotonic=lambda: clock["now"], sleep=lambda _s: None),
    )
    monkeypatch.setattr(hold_guest, "timer_pass_running", lambda: False)

    class EarlyTimeoutServer:
        def __init__(self):
            self.deadline = 5.0
            self.held = False
            self.calls = 0

        def call(self, path, body=None, *, method=None):
            self.calls += 1
            if path == hold_guest.DRAIN:
                if body is not None:
                    self.held = True
                elif method == "DELETE":
                    self.held = False
                elif self.calls >= 4:
                    raise TimeoutError
                return {
                    "draining": self.held,
                    "saved": self.held,
                    "activeRuns": 1,
                    "pendingWakes": 0,
                }
            return [{"id": "c"}] if path == "/api/companies" else []

    server: Any = EarlyTimeoutServer()
    with pytest.raises(TimeoutError):
        hold_guest.hold(server, 5, 5.0, lambda: None)
    assert not server.held


class DeadlineBoundServer(Server):
    """Refuses any call once its deadline passes, as ``Paperclip.call`` does."""

    def __init__(self, deadline, *, delete_fails=None):
        super().__init__(active=1)
        self.deadline = deadline
        self.delete_fails = delete_fails
        self.deletes = 0

    def call(self, path, body=None, *, method=None):
        if self.deadline - hold_guest.time.monotonic() <= 0:  # type: ignore[attr-defined]
            raise TimeoutError
        if method == "DELETE":
            self.deletes += 1
            if self.delete_fails is not None:
                raise self.delete_fails
        return super().call(path, body, method=method)


def test_a_drain_timeout_still_sends_the_release(capsys):
    server = DeadlineBoundServer(deadline=6)

    with pytest.raises(drain_guest_common.DrainError, match="did not drain"):
        hold_guest.hold(server, 6, 6, lambda: None)

    assert server.deletes == 1
    assert not server.draining
    out = capsys.readouterr().out
    assert "New Paperclip runs start again." in out
    assert "Could not" not in out


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (TimeoutError(), "no answer within"),
        (drain_guest_common.DrainError("HTTP 500"), "HTTP 500"),
    ],
)
def test_a_failed_release_after_a_drain_timeout_names_the_reason(
    capsys, failure, reason
):
    server = DeadlineBoundServer(deadline=6, delete_fails=failure)

    with pytest.raises(drain_guest_common.DrainError, match="did not drain"):
        hold_guest.hold(server, 6, 6, lambda: None)

    assert server.deletes == 1
    out = capsys.readouterr().out
    assert "start again" not in out
    assert '("")' not in out
    assert reason in out
    assert "Could not confirm that the hold ended" in out
