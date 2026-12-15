from __future__ import annotations

import pytest
from conftest import actor

from collective_board.errors import CollectiveError
from collective_board.queries import Reader

SCOPE = {"public_context": False, "allowed_domains": [], "resource_hints": []}


def test_messages_delivery_and_ack_are_separate(service, repo):
    alice = actor(service, repo, "alice")
    bob = actor(service, repo, "bob")
    post = service.post(
        alice["context_token"],
        "codex",
        operation_id="post-1",
        kind="fyi",
        body="Useful note",
        to=[bob["session_id"]],
        ack_required=True,
    )
    inbox = Reader(service).read(token=bob["context_token"], vendor="codex", view="inbox")
    assert inbox["items"][0]["delivery"]["acknowledged_at"] is None
    service.acknowledge(bob["context_token"], "codex", [post["message_id"]], "ack-1")
    assert (
        Reader(service).read(token=bob["context_token"], vendor="codex", view="inbox")["items"]
        == []
    )


def test_award_start_result_and_review(service, repo):
    requester = actor(service, repo, "requester")
    worker = actor(service, repo, "worker", capabilities=("code",), accepting=True)
    created = service.request(
        requester["context_token"],
        "codex",
        operation_id="request-1",
        action="create",
        capability="code",
        brief="Implement bounded change",
        deliverable="Patch and test result",
        scope=SCOPE,
        subject="Help",
    )
    offered = service.offer(
        worker["context_token"],
        "codex",
        request_id=created["request_id"],
        action="offer",
        body="I can help",
        operation_id="offer-1",
    )
    award = service.award(
        requester["context_token"],
        "codex",
        request_id=created["request_id"],
        offer_id=offered["offer_id"],
        expected_revision=1,
        operation_id="award-1",
    )
    started = service.task(
        worker["context_token"],
        "codex",
        attempt_id=award["attempt_id"],
        action="start",
        expected_revision=2,
        operation_id="start-1",
    )
    assert started["status"] == "running"
    result = service.task(
        worker["context_token"],
        "codex",
        attempt_id=award["attempt_id"],
        action="result",
        expected_revision=3,
        body="Tests pass",
        operation_id="result-1",
    )
    reviewed = service.request(
        requester["context_token"],
        "codex",
        operation_id="review-1",
        action="accept_result",
        request_id=created["request_id"],
        attempt_id=award["attempt_id"],
        expected_revision=result["revision"],
        review="Accepted",
    )
    assert reviewed["status"] == "succeeded"


def test_idempotent_award_and_conflicting_key(service, repo):
    requester = actor(service, repo, "requester")
    worker = actor(service, repo, "worker", capabilities=("review",), accepting=True)
    created = service.request(
        requester["context_token"],
        "codex",
        operation_id="request-1",
        action="create",
        capability="review",
        brief="Review this",
        deliverable="Review notes",
        scope=SCOPE,
        subject="Review",
    )
    offer = service.offer(
        worker["context_token"],
        "codex",
        request_id=created["request_id"],
        action="offer",
        body="Available",
        operation_id="offer-1",
    )
    first = service.award(
        requester["context_token"],
        "codex",
        request_id=created["request_id"],
        offer_id=offer["offer_id"],
        expected_revision=1,
        operation_id="same-award",
    )
    second = service.award(
        requester["context_token"],
        "codex",
        request_id=created["request_id"],
        offer_id=offer["offer_id"],
        expected_revision=1,
        operation_id="same-award",
    )
    assert first["attempt_id"] == second["attempt_id"]
    assert second["replayed"] is True
    with pytest.raises(CollectiveError, match="different input"):
        service.award(
            requester["context_token"],
            "codex",
            request_id=created["request_id"],
            offer_id=999,
            expected_revision=1,
            operation_id="same-award",
        )


def test_reservation_batch_is_all_or_nothing(service, repo):
    alice = actor(service, repo, "alice")
    bob = actor(service, repo, "bob")
    granted = service.claim(
        alice["context_token"],
        "codex",
        requested=[{"scope": "directory", "target": "src"}],
        operation_id="claim-a",
    )
    assert granted["granted"] is True
    denied = service.claim(
        bob["context_token"],
        "codex",
        requested=[
            {"scope": "file", "target": "free.txt"},
            {"scope": "file", "target": "src/a.py"},
        ],
        operation_id="claim-b",
    )
    assert denied["granted"] is False
    claims = Reader(service).read(token=None, vendor=None, view="claims", include_released=True)[
        "items"
    ]
    assert all(item["target"] != "free.txt" for item in claims)


def test_pause_requires_worker_ack(service, repo):
    requester = actor(service, repo, "requester")
    worker = actor(service, repo, "worker", capabilities=("code",), accepting=True)
    created = service.request(
        requester["context_token"],
        "codex",
        operation_id="request",
        action="create",
        capability="code",
        brief="Work",
        deliverable="Result",
        scope=SCOPE,
        subject="Task",
    )
    offer = service.offer(
        worker["context_token"],
        "codex",
        request_id=created["request_id"],
        action="offer",
        body="Yes",
        operation_id="offer",
    )
    award = service.award(
        requester["context_token"],
        "codex",
        request_id=created["request_id"],
        offer_id=offer["offer_id"],
        expected_revision=1,
        operation_id="award",
    )
    pending = service.request(
        requester["context_token"],
        "codex",
        operation_id="pause",
        action="pause",
        request_id=created["request_id"],
        expected_revision=2,
        reason="Please pause",
    )
    assert pending == {
        "request_id": created["request_id"],
        "status": "assigned",
        "control": "pause",
        "revision": 3,
    }
    stopped = service.task(
        worker["context_token"],
        "codex",
        attempt_id=award["attempt_id"],
        action="ack_pause",
        expected_revision=3,
        body="Stopped",
        operation_id="ack-pause",
    )
    assert stopped["status"] == "paused"


def test_heartbeat_does_not_renew_unstarted_award(service, repo, clock):
    requester = actor(service, repo, "requester")
    worker = actor(service, repo, "worker", capabilities=("code",), accepting=True)
    created = service.request(
        requester["context_token"],
        "codex",
        operation_id="request",
        action="create",
        capability="code",
        brief="Work",
        deliverable="Result",
        scope=SCOPE,
        subject="Task",
    )
    offer = service.offer(
        worker["context_token"],
        "codex",
        request_id=created["request_id"],
        action="offer",
        body="Yes",
        operation_id="offer",
    )
    award = service.award(
        requester["context_token"],
        "codex",
        request_id=created["request_id"],
        offer_id=offer["offer_id"],
        expected_revision=1,
        operation_id="award",
    )
    before = Reader(service).read(
        token=None, vendor=None, view="request", request_id=created["request_id"]
    )["request"]["current_attempt"]["lease_expires_at"]
    clock.advance(30)
    service.heartbeat(worker["context_token"], "codex")
    after = Reader(service).read(
        token=None, vendor=None, view="request", request_id=created["request_id"]
    )["request"]["current_attempt"]["lease_expires_at"]
    assert award["status"] == "assigned"
    assert after == before


def test_expired_attempt_claim_can_be_reacquired_explicitly(service, repo, clock):
    requester = actor(service, repo, "requester")
    worker = actor(service, repo, "worker", capabilities=("code",), accepting=True)
    created = service.request(
        requester["context_token"],
        "codex",
        operation_id="request",
        action="create",
        capability="code",
        brief="Work",
        deliverable="Result",
        scope=SCOPE,
        subject="Task",
    )
    offer = service.offer(
        worker["context_token"],
        "codex",
        request_id=created["request_id"],
        action="offer",
        body="Yes",
        operation_id="offer",
    )
    award = service.award(
        requester["context_token"],
        "codex",
        request_id=created["request_id"],
        offer_id=offer["offer_id"],
        expected_revision=1,
        operation_id="award",
    )
    resource = [{"scope": "file", "target": "src/work.py"}]
    service.claim(
        worker["context_token"],
        "codex",
        requested=resource,
        attempt_id=award["attempt_id"],
        operation_id="attempt-claim",
    )
    clock.advance(121)
    service.heartbeat(worker["context_token"], "codex")
    claim = Reader(service).read(token=None, vendor=None, view="claims", include_released=True)[
        "items"
    ][0]
    assert claim["effective"] is False
    reacquired = service.claim(
        worker["context_token"],
        "codex",
        requested=resource,
        operation_id="fresh-claim",
    )
    assert reacquired["granted"] is True
