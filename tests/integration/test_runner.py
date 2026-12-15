from __future__ import annotations

from conftest import actor

from collective_board.queries import Reader
from collective_board.runner import FAKE_RESULT


def test_fake_runner_offer_award_result_review(service, repo):
    requester = actor(service, repo, "requester")
    created = service.request(
        requester["context_token"],
        "codex",
        operation_id="research-request",
        action="create",
        capability="research_web",
        brief="Check the public SQLite WAL note",
        deliverable="Sources and concise findings",
        scope={
            "public_context": True,
            "allowed_domains": ["sqlite.org"],
            "resource_hints": [],
        },
        subject="SQLite research",
    )
    run = service.start_runner(
        backend="fake",
        profile_name="fake",
        profile={"domains": ["sqlite.org"]},
        model=None,
        slots=1,
        job_cents=0,
        authorized_cents=0,
    )
    assert service.runner_tick(run["run_id"])["offered"] == 1
    detail = Reader(service).read(
        token=None,
        vendor=None,
        view="request",
        request_id=created["request_id"],
    )["request"]
    offer = detail["offers"][0]
    award = service.award(
        requester["context_token"],
        "codex",
        request_id=created["request_id"],
        offer_id=offer["id"],
        expected_revision=1,
        operation_id="research-award",
    )
    tick = service.runner_tick(run["run_id"], fake_result=FAKE_RESULT)
    assert tick == {"offered": 0, "started": 1, "completed": 1}
    request = Reader(service).read(
        token=None,
        vendor=None,
        view="request",
        request_id=created["request_id"],
    )["request"]
    assert request["status"] == "result_ready"
    accepted = service.request(
        requester["context_token"],
        "codex",
        operation_id="research-accept",
        action="accept_result",
        request_id=created["request_id"],
        attempt_id=award["attempt_id"],
        expected_revision=request["revision"],
        review="Accepted fake lifecycle evidence",
    )
    assert accepted["status"] == "succeeded"
    service.stop_runner(run["run_id"])


def test_runner_does_not_offer_outside_profile_domains(service, repo):
    requester = actor(service, repo, "requester")
    service.request(
        requester["context_token"],
        "codex",
        operation_id="research-request",
        action="create",
        capability="research_web",
        brief="Research elsewhere",
        deliverable="Sources",
        scope={
            "public_context": True,
            "allowed_domains": ["example.com"],
            "resource_hints": [],
        },
        subject="Other domain",
    )
    run = service.start_runner(
        backend="fake",
        profile_name="fake",
        profile={"domains": ["sqlite.org"]},
        model=None,
        slots=1,
        job_cents=0,
        authorized_cents=0,
    )
    assert service.runner_tick(run["run_id"])["offered"] == 0
    service.stop_runner(run["run_id"])
