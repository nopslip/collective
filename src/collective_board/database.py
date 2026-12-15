"""SQLite factories and the version-one schema."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

from .constants import DEFAULT_BUSY_TIMEOUT_MS, MIN_SQLITE_VERSION, SCHEMA_VERSION
from .errors import CollectiveError

DDL = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    actor_type TEXT NOT NULL CHECK (actor_type IN ('interactive','worker')),
    vendor TEXT NOT NULL CHECK (vendor IN ('claude','codex','runner')),
    native_id TEXT,
    context_token TEXT UNIQUE,
    runner_run_id TEXT REFERENCES runner_runs(id),
    runner_slot INTEGER CHECK (runner_slot BETWEEN 1 AND 2),
    worktree TEXT NOT NULL,
    branch TEXT,
    head_commit TEXT,
    goal TEXT,
    capabilities_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(capabilities_json)),
    accepting_work INTEGER NOT NULL DEFAULT 0 CHECK (accepting_work IN (0,1)),
    status TEXT NOT NULL CHECK (status IN ('active','closed')),
    started_at INTEGER NOT NULL,
    last_heartbeat INTEGER NOT NULL,
    last_injected_at INTEGER,
    closed_at INTEGER,
    run_number INTEGER NOT NULL DEFAULT 1 CHECK (run_number >= 1),
    UNIQUE (vendor, native_id),
    UNIQUE (runner_run_id, runner_slot),
    CHECK ((actor_type='interactive' AND vendor IN ('claude','codex')
            AND native_id IS NOT NULL AND context_token IS NOT NULL
            AND runner_run_id IS NULL AND runner_slot IS NULL)
        OR (actor_type='worker' AND vendor='runner'
            AND native_id IS NULL AND context_token IS NULL
            AND runner_run_id IS NOT NULL AND runner_slot IS NOT NULL)),
    CHECK ((status='active' AND closed_at IS NULL)
        OR (status='closed' AND closed_at IS NOT NULL))
);
CREATE TABLE threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject TEXT NOT NULL,
    created_by TEXT NOT NULL REFERENCES sessions(id),
    created_at INTEGER NOT NULL
);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id INTEGER REFERENCES threads(id),
    sender_id TEXT REFERENCES sessions(id),
    kind TEXT NOT NULL CHECK (kind IN ('note','fyi','commit','decision','blocked',
        'question','reply','summary','lifecycle','request','offer','assignment',
        'progress','result','control','state')),
    body TEXT NOT NULL,
    ref TEXT,
    reply_to INTEGER REFERENCES messages(id),
    source TEXT NOT NULL CHECK (source IN ('agent','hook','git','service','runner','operator')),
    event_key TEXT UNIQUE,
    created_at INTEGER NOT NULL,
    CHECK (sender_id IS NOT NULL OR (kind='commit' AND source='git')
        OR (source='operator' AND kind IN ('state','lifecycle')))
);
CREATE UNIQUE INDEX message_commit_once ON messages(ref) WHERE kind='commit';
CREATE INDEX message_thread_feed ON messages(thread_id,id);
CREATE INDEX message_kind_feed ON messages(kind,id DESC);
CREATE TABLE deliveries (
    message_id INTEGER NOT NULL REFERENCES messages(id),
    recipient_id TEXT NOT NULL REFERENCES sessions(id),
    ack_required INTEGER NOT NULL DEFAULT 0 CHECK (ack_required IN (0,1)),
    delivered_at INTEGER,
    acknowledged_at INTEGER,
    PRIMARY KEY (message_id,recipient_id),
    CHECK (acknowledged_at IS NULL OR delivered_at IS NOT NULL)
);
CREATE INDEX delivery_inbox ON deliveries(recipient_id,message_id);
CREATE TABLE runner_runs (
    id TEXT PRIMARY KEY,
    backend TEXT NOT NULL CHECK (backend IN ('fake','claude')),
    profile_name TEXT NOT NULL,
    profile_json TEXT NOT NULL CHECK (json_valid(profile_json)),
    model TEXT,
    status TEXT NOT NULL CHECK (status IN ('active','stopped','lost')),
    slots INTEGER NOT NULL CHECK (slots BETWEEN 1 AND 2),
    job_cents INTEGER NOT NULL CHECK (job_cents >= 0),
    authorized_cents INTEGER NOT NULL CHECK (authorized_cents >= 0),
    reserved_cents INTEGER NOT NULL DEFAULT 0 CHECK (reserved_cents >= 0),
    started_at INTEGER NOT NULL,
    last_heartbeat INTEGER NOT NULL,
    CHECK (reserved_cents <= authorized_cents AND job_cents <= authorized_cents),
    CHECK ((backend='fake' AND job_cents=0 AND authorized_cents=0)
        OR (backend='claude' AND model IS NOT NULL AND job_cents>0))
);
CREATE UNIQUE INDEX one_active_runner ON runner_runs((1)) WHERE status='active';
CREATE TABLE requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id INTEGER NOT NULL REFERENCES threads(id),
    requester_id TEXT NOT NULL REFERENCES sessions(id),
    capability TEXT NOT NULL CHECK (capability IN ('research_web','review','code')),
    brief TEXT NOT NULL,
    deliverable TEXT NOT NULL,
    scope_json TEXT NOT NULL CHECK (json_valid(scope_json)),
    status TEXT NOT NULL CHECK (status IN ('open','assigned','running','paused',
        'result_ready','succeeded','failed','cancelled','orphaned')),
    control TEXT NOT NULL DEFAULT 'none' CHECK (control IN ('none','pause','cancel')),
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    generation INTEGER NOT NULL DEFAULT 0 CHECK (generation >= 0),
    current_attempt_id INTEGER,
    offer_deadline INTEGER NOT NULL,
    execution_timeout_s INTEGER NOT NULL CHECK (execution_timeout_s BETWEEN 30 AND 1800),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    FOREIGN KEY (id,current_attempt_id) REFERENCES attempts(request_id,id)
);
CREATE INDEX requests_state ON requests(status,id);
CREATE TABLE offers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id INTEGER NOT NULL REFERENCES requests(id),
    worker_id TEXT NOT NULL REFERENCES sessions(id),
    generation INTEGER NOT NULL CHECK (generation >= 0),
    body TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('offered','withdrawn','selected','not_selected')),
    created_at INTEGER NOT NULL,
    UNIQUE (request_id,worker_id,generation)
);
CREATE TABLE attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id INTEGER NOT NULL REFERENCES requests(id),
    generation INTEGER NOT NULL CHECK (generation >= 1),
    offer_id INTEGER NOT NULL UNIQUE REFERENCES offers(id),
    worker_id TEXT NOT NULL REFERENCES sessions(id),
    runner_run_id TEXT REFERENCES runner_runs(id),
    state TEXT NOT NULL CHECK (state IN ('assigned','running','paused','result_ready',
        'succeeded','failed','cancelled','orphaned','abandoned')),
    assigned_at INTEGER NOT NULL,
    started_at INTEGER,
    lease_expires_at INTEGER NOT NULL,
    finished_at INTEGER,
    result_message_id INTEGER REFERENCES messages(id),
    provider_session_ref TEXT,
    budget_cents INTEGER NOT NULL DEFAULT 0 CHECK (budget_cents >= 0),
    UNIQUE (request_id,generation),
    UNIQUE (request_id,id)
);
CREATE UNIQUE INDEX one_executing_attempt_per_request ON attempts(request_id)
    WHERE state IN ('assigned','running');
CREATE UNIQUE INDEX one_executing_attempt_per_worker ON attempts(worker_id)
    WHERE state IN ('assigned','running');
CREATE TABLE claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL REFERENCES sessions(id),
    attempt_id INTEGER REFERENCES attempts(id),
    scope TEXT NOT NULL CHECK (scope IN ('file','directory','component')),
    target TEXT NOT NULL,
    acquired_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    released_at INTEGER,
    CHECK (expires_at >= acquired_at),
    CHECK (released_at IS NULL OR released_at >= acquired_at)
);
CREATE UNIQUE INDEX one_unreleased_exact_claim ON claims(owner_id,scope,target)
    WHERE released_at IS NULL;
CREATE INDEX claims_lookup ON claims(scope,target) WHERE released_at IS NULL;
CREATE TABLE operations (
    actor_id TEXT NOT NULL REFERENCES sessions(id),
    op_id TEXT NOT NULL,
    method TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    response_json TEXT NOT NULL CHECK (json_valid(response_json)),
    created_at INTEGER NOT NULL,
    PRIMARY KEY (actor_id,op_id)
);
"""


def require_supported_sqlite() -> None:
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        wanted = ".".join(map(str, MIN_SQLITE_VERSION))
        found = sqlite3.sqlite_version
        raise CollectiveError(
            "SCHEMA_UNSUPPORTED",
            f"Collective requires linked SQLite >= {wanted}; Python links {found}. "
            "Install a Python runtime with a patched SQLite library.",
        )


def _configure(connection: sqlite3.Connection, busy_timeout_ms: int) -> None:
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    connection.execute("PRAGMA synchronous=FULL")


def connect_write(
    path: Path, *, busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS
) -> sqlite3.Connection:
    require_supported_sqlite()
    connection = sqlite3.connect(path, timeout=busy_timeout_ms / 1000, isolation_level=None)
    _configure(connection, busy_timeout_ms)
    return connection


def connect_read(path: Path) -> sqlite3.Connection:
    require_supported_sqlite()
    if not path.is_file():
        raise CollectiveError("NOT_FOUND", f"board database does not exist: {path}")
    uri = "file:" + quote(os.fspath(path), safe="/") + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA query_only=ON")
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version != SCHEMA_VERSION:
        connection.close()
        raise CollectiveError(
            "SCHEMA_UNSUPPORTED", f"board schema is version {version}, expected 1"
        )
    return connection


def _statements(script: str) -> Iterator[str]:
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            yield statement.strip()
            statement = ""
    if statement.strip():
        raise RuntimeError("incomplete schema statement")


def initialize(path: Path) -> None:
    require_supported_sqlite()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    old_umask = os.umask(0o077)
    try:
        connection = connect_write(path)
    finally:
        os.umask(old_umask)
    try:
        mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if str(mode).lower() != "wal":
            raise CollectiveError("SCHEMA_UNSUPPORTED", "SQLite refused WAL journal mode")
        connection.execute("BEGIN IMMEDIATE")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            connection.commit()
            return
        if version > SCHEMA_VERSION:
            raise CollectiveError(
                "SCHEMA_UNSUPPORTED", f"board schema {version} is newer than this tool"
            )
        objects = connection.execute(
            "SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT 1"
        ).fetchone()
        if version == 0 and objects:
            raise CollectiveError(
                "SCHEMA_UNSUPPORTED", "refusing unknown nonempty version-0 database"
            )
        for statement in _statements(DDL):
            connection.execute(statement)
        connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        connection.commit()
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()
    os.chmod(path, 0o600)


@contextmanager
def transaction(path: Path, *, busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS):
    connection = connect_write(path, busy_timeout_ms=busy_timeout_ms)
    try:
        connection.execute("BEGIN IMMEDIATE")
        yield connection
        connection.commit()
    except sqlite3.OperationalError as exc:
        if connection.in_transaction:
            connection.rollback()
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise CollectiveError("DB_BUSY", "board database is busy", retryable=True) from exc
        raise
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def backup(source: Path, destination: Path) -> None:
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with connect_read(source) as source_db, sqlite3.connect(destination) as target_db:
        source_db.backup(target_db)
    os.chmod(destination, 0o600)
