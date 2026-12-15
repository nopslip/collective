from __future__ import annotations

import pytest
from conftest import actor

from collective_board.errors import CollectiveError
from collective_board.queries import Reader


def test_counts_are_exact_before_pagination_and_cursor_binds_filters(service, repo):
    alice = actor(service, repo, "alice")
    for index in range(3):
        service.post(
            alice["context_token"],
            "codex",
            operation_id=f"post-{index}",
            kind="fyi",
            body=f"message {index}",
        )

    first = Reader(service).read(token=None, vendor=None, view="messages", kind="fyi", limit=1)
    assert first["count"] == 3
    assert len(first["items"]) == 1
    assert first["next_cursor"]

    second = Reader(service).read(
        token=None,
        vendor=None,
        view="messages",
        kind="fyi",
        limit=1,
        cursor=first["next_cursor"],
    )
    assert second["count"] == 3
    assert second["items"][0]["id"] < first["items"][0]["id"]

    with pytest.raises(CollectiveError, match="cursor does not match"):
        Reader(service).read(
            token=None,
            vendor=None,
            view="messages",
            kind="note",
            limit=1,
            cursor=first["next_cursor"],
        )


def test_claim_overlap_filter_counts_before_truncation(service, repo):
    alice = actor(service, repo, "alice")
    service.claim(
        alice["context_token"],
        "codex",
        requested=[
            {"scope": "file", "target": "a.txt"},
            {"scope": "file", "target": "b.txt"},
            {"scope": "directory", "target": "src"},
        ],
        operation_id="claims",
    )

    result = Reader(service).read(
        token=None,
        vendor=None,
        view="claims",
        scope="file",
        target="src/module.py",
        limit=1,
    )
    assert result["count"] == 1
    assert result["items"][0]["target"] == "src"
    assert result["next_cursor"] is None


def test_recent_activity_expires_without_erasing_history(service, repo, clock):
    alice = actor(service, repo, "alice")
    service.post(
        alice["context_token"], "codex", operation_id="signal", kind="note", body="Plan ready"
    )
    reader = Reader(service)
    recent = reader.read(token=None, vendor=None, view="overview")
    assert recent["counts"]["recent_coordination_messages"] == 1
    assert recent["counts"]["fresh_sessions"] == 1
    clock.advance(600)
    quiet = reader.read(token=None, vendor=None, view="overview")
    assert quiet["counts"]["recent_coordination_messages"] == 0
    assert quiet["counts"]["fresh_sessions"] == 0
    assert quiet["counts"]["coordination_messages"] == 1
    assert quiet["sessions"][0]["elapsed_seconds"] == 600
    assert quiet["sessions"][0]["board_idle_seconds"] == 600
