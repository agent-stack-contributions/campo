"""A native mergeability race must not hide a real gate refusal."""

from unittest.mock import Mock, patch

import pytest

from .test_delivery import merge


def test_merge_waits_for_transient_recheck_without_changing_requested_head():
    forge = Mock(events=[])
    forge.api.side_effect = [
        (200, {"mergeable": True}),
        (405, {"message": "Please try again later"}),
        (200, {"mergeable": True}),
        (201, None),
    ]
    with patch("tests.forgejo.test_delivery.time.sleep") as sleep:
        assert merge(forge, 1, "reviewed-head", queued=True) == (201, None)
    sleep.assert_called_once_with(1)
    posts = [call for call in forge.api.call_args_list if call.args[1] == "POST"]
    assert len(posts) == 2
    assert posts[0] == posts[1]
    assert posts[0].args[3]["head_commit_id"] == "reviewed-head"
    assert "force_merge" not in posts[0].args[3]


@pytest.mark.parametrize(
    ("status", "message"),
    [(405, "Not all required status checks successful"), (409, "head out of date")],
)
def test_merge_does_not_retry_gate_or_revision_refusal(status, message):
    forge = Mock(events=[])
    forge.api.side_effect = [
        (200, {"mergeable": True}),
        (status, {"message": message}),
    ]
    with patch("tests.forgejo.test_delivery.time.sleep") as sleep:
        assert merge(forge, 1, "reviewed-head") == (status, {"message": message})
    sleep.assert_not_called()
    assert forge.api.call_count == 2


def test_merge_recheck_has_a_deadline():
    forge = Mock(events=[])
    forge.api.side_effect = [
        response
        for _ in range(90)
        for response in (
            (200, {"mergeable": True}),
            (405, {"message": "Please try again later"}),
        )
    ]
    with patch("tests.forgejo.test_delivery.time.sleep") as sleep:
        with pytest.raises(AssertionError, match="did not settle"):
            merge(forge, 1, "reviewed-head")
    assert sleep.call_count == 90
    assert len(forge.events) == 90
