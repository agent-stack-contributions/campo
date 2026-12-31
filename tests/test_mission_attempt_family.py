"""Tests for attempt-family review guidance on standing mission queues."""

from control_plane.sandbox import missions
from tests.test_sandbox_missions import spec


def test_queue_records_attempt_family_when_children_repeat() -> None:
    parsed = missions.parse({"missions": spec()})
    body = missions.describe("reporting", parsed["missions"]["reporting"])
    flat = " ".join(body.split())
    assert (
        "- When a child finishes, record its outcome and the decision on "
        "this queue so the next prioritization can build on it. If earlier "
        "children asked the same question or used the same data, also record "
        "what this one changed in the decision, what new independent evidence "
        "it added, its cost if known, and what remains unresolved for the "
        "customer. Then choose: continue, combine, switch approach, involve "
        "another specialty or stop, and say why." in flat
    )
    assert "consolidate" not in flat  # queue wording is "combine"
