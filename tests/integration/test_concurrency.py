from __future__ import annotations

import multiprocessing

from conftest import actor

from collective_board.database import connect_read
from collective_board.queries import Reader
from collective_board.repository import discover
from collective_board.service import Service


def _claim_worker(root, token, operation_id, barrier, queue):
    service = Service(discover(root))
    barrier.wait()
    try:
        result = service.claim(
            token,
            "codex",
            requested=[{"scope": "directory", "target": "src/api"}],
            operation_id=operation_id,
        )
        queue.put(("ok", result))
    except Exception as exc:
        queue.put(("error", type(exc).__name__, str(exc)))


def _post_worker(root, token, prefix, barrier, queue):
    service = Service(discover(root))
    barrier.wait()
    try:
        for index in range(100):
            service.post(
                token,
                "codex",
                operation_id=f"{prefix}-{index}",
                kind="note",
                body=f"{prefix} message {index}",
            )
        queue.put("ok")
    except Exception as exc:
        queue.put((type(exc).__name__, str(exc)))


def _award_worker(root, token, request_id, offer_id, operation_id, barrier, queue):
    service = Service(discover(root))
    barrier.wait()
    try:
        result = service.award(
            token,
            "codex",
            request_id=request_id,
            offer_id=offer_id,
            expected_revision=1,
            operation_id=operation_id,
        )
        queue.put(("ok", result))
    except Exception as exc:
        queue.put(("error", getattr(exc, "code", type(exc).__name__)))


def test_two_processes_cannot_grant_overlapping_batches(service, repo):
    first = actor(service, repo, "first")
    second = actor(service, repo, "second")
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    queue = context.Queue()
    processes = [
        context.Process(
            target=_claim_worker,
            args=(str(repo.worktree), session["context_token"], f"claim-{index}", barrier, queue),
        )
        for index, session in enumerate((first, second))
    ]
    for process in processes:
        process.start()
    results = [queue.get(timeout=10) for _ in processes]
    for process in processes:
        process.join(10)
        assert process.exitcode == 0
    assert sorted(result[1]["granted"] for result in results) == [False, True]


def test_two_processes_append_without_loss(service, repo):
    writer = actor(service, repo, "writer")
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    queue = context.Queue()
    processes = [
        context.Process(
            target=_post_worker,
            args=(str(repo.worktree), writer["context_token"], prefix, barrier, queue),
        )
        for prefix in ("left", "right")
    ]
    for process in processes:
        process.start()
    assert [queue.get(timeout=20) for _ in processes] == ["ok", "ok"]
    for process in processes:
        process.join(10)
        assert process.exitcode == 0
    with connect_read(repo.database_path) as db:
        bodies = [row[0] for row in db.execute("SELECT body FROM messages WHERE kind='note'")]
        assert len(bodies) == 200
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_concurrent_awards_create_one_attempt(service, repo):
    requester = actor(service, repo, "requester")
    workers = [
        actor(service, repo, name, capabilities=("review",), accepting=True)
        for name in ("one", "two")
    ]
    created = service.request(
        requester["context_token"],
        "codex",
        operation_id="request",
        action="create",
        capability="review",
        brief="Review",
        deliverable="Notes",
        scope={"public_context": False, "allowed_domains": [], "resource_hints": []},
        subject="Concurrent award",
    )
    offers = [
        service.offer(
            worker["context_token"],
            "codex",
            request_id=created["request_id"],
            action="offer",
            body="Available",
            operation_id=f"offer-{index}",
        )
        for index, worker in enumerate(workers)
    ]
    context = multiprocessing.get_context("spawn")
    barrier, queue = context.Barrier(2), context.Queue()
    processes = [
        context.Process(
            target=_award_worker,
            args=(
                str(repo.worktree),
                requester["context_token"],
                created["request_id"],
                offer["offer_id"],
                f"award-{index}",
                barrier,
                queue,
            ),
        )
        for index, offer in enumerate(offers)
    ]
    for process in processes:
        process.start()
    results = [queue.get(timeout=10) for _ in processes]
    for process in processes:
        process.join(10)
    assert sum(result[0] == "ok" for result in results) == 1
    with connect_read(repo.database_path) as db:
        assert db.execute("SELECT count(*) FROM attempts").fetchone()[0] == 1


def test_concurrent_runner_awards_cannot_oversubscribe_budget(service, repo):
    requester = actor(service, repo, "requester")
    requests = [
        service.request(
            requester["context_token"],
            "codex",
            operation_id=f"request-{index}",
            action="create",
            capability="research_web",
            brief=f"Research {index}",
            deliverable="Sources",
            scope={
                "public_context": True,
                "allowed_domains": ["sqlite.org"],
                "resource_hints": [],
            },
            subject=f"Budget {index}",
        )
        for index in range(2)
    ]
    run = service.start_runner(
        backend="claude",
        profile_name="test-only",
        profile={"domains": ["sqlite.org"]},
        model="test-model",
        slots=2,
        job_cents=100,
        authorized_cents=100,
    )
    service.runner_tick(run["run_id"])
    chosen = []
    used_workers = set()
    for request in requests:
        detail = Reader(service).read(
            token=None, vendor=None, view="request", request_id=request["request_id"]
        )["request"]
        offer = next(item for item in detail["offers"] if item["worker_id"] not in used_workers)
        used_workers.add(offer["worker_id"])
        chosen.append((request, offer))
    context = multiprocessing.get_context("spawn")
    barrier, queue = context.Barrier(2), context.Queue()
    processes = [
        context.Process(
            target=_award_worker,
            args=(
                str(repo.worktree),
                requester["context_token"],
                request["request_id"],
                offer["id"],
                f"budget-award-{index}",
                barrier,
                queue,
            ),
        )
        for index, (request, offer) in enumerate(chosen)
    ]
    for process in processes:
        process.start()
    results = [queue.get(timeout=10) for _ in processes]
    for process in processes:
        process.join(10)
    assert sum(result[0] == "ok" for result in results) == 1
    assert any(result == ("error", "BUDGET_UNAVAILABLE") for result in results)
    with connect_read(repo.database_path) as db:
        reserved = db.execute(
            "SELECT reserved_cents FROM runner_runs WHERE id=?", (run["run_id"],)
        ).fetchone()[0]
        assert reserved == 100
