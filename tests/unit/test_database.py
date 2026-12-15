from __future__ import annotations

import sqlite3
import subprocess
import threading
import time

import pytest

from collective_board.constants import SCHEMA_VERSION
from collective_board.database import connect_read, connect_write, initialize, transaction
from collective_board.errors import CollectiveError
from collective_board.repository import discover


def test_schema_is_complete_and_read_only(repo):
    with connect_read(repo.database_path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {
            "sessions",
            "threads",
            "messages",
            "deliveries",
            "runner_runs",
            "requests",
            "offers",
            "attempts",
            "claims",
            "operations",
        } <= tables
        with pytest.raises(sqlite3.OperationalError):
            db.execute("INSERT INTO threads(subject,created_by,created_at) VALUES ('x','y',1)")


def test_linked_worktree_shares_board(repo, tmp_path):
    linked = tmp_path / "linked"
    subprocess.run(
        ["git", "-C", repo.worktree, "worktree", "add", "-q", "-b", "linked-test", linked],
        check=True,
    )
    linked_repo = discover(linked)
    assert linked_repo.common_git_dir == repo.common_git_dir
    assert linked_repo.database_path == repo.database_path


def test_unknown_version_zero_database_is_rejected(tmp_path):
    path = tmp_path / "board.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE surprise(value TEXT)")
    with pytest.raises(CollectiveError, match="unknown nonempty"):
        initialize(path)


def _hold_write_lock(path, started, release):
    with connect_write(path) as db:
        db.execute("BEGIN IMMEDIATE")
        started.set()
        release.wait(2)
        db.commit()


def test_busy_timeout_waits_for_short_lock(repo):
    started, release = threading.Event(), threading.Event()
    holder = threading.Thread(target=_hold_write_lock, args=(repo.database_path, started, release))
    holder.start()
    assert started.wait(1)
    timer = threading.Timer(0.05, release.set)
    timer.start()
    before = time.monotonic()
    with transaction(repo.database_path, busy_timeout_ms=500):
        pass
    assert time.monotonic() - before >= 0.03
    holder.join(1)
    timer.join(1)


def test_busy_timeout_is_bounded(repo):
    started, release = threading.Event(), threading.Event()
    holder = threading.Thread(target=_hold_write_lock, args=(repo.database_path, started, release))
    holder.start()
    assert started.wait(1)
    before = time.monotonic()
    with (
        pytest.raises(CollectiveError) as caught,
        transaction(repo.database_path, busy_timeout_ms=30),
    ):
        pass
    assert caught.value.code == "DB_BUSY"
    assert time.monotonic() - before < 0.5
    release.set()
    holder.join(1)
