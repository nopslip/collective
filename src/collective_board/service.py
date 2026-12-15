"""Transactional domain service used by MCP, hooks, CLI, and the runner."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any

from .constants import (
    ASSIGNED_LEASE_S,
    CAPABILITIES,
    INTERACTIVE_LEASE_S,
    PUBLIC_MESSAGE_KINDS,
    RUNNER_LEASE_S,
    SESSION_STALE_S,
)
from .database import connect_write
from .errors import CollectiveError, invalid
from .identity import new_context_token, session_id, validate_native_id
from .repository import Repository, observe_worktree
from .validation import op_id as validate_op_id
from .validation import overlaps, resources, text, validate_scope

Json = dict[str, Any]
TERMINAL = {"succeeded", "failed", "cancelled"}
EXECUTING = {"assigned", "running"}


class Service:
    def __init__(self, repository: Repository, *, clock: Callable[[], float] = time.time):
        self.repository = repository
        self.path = repository.database_path
        self.clock = clock

    def now(self) -> int:
        return int(self.clock())

    @contextmanager
    def _transaction(self):
        connection = connect_write(self.path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except sqlite3.OperationalError as exc:
            connection.rollback()
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise CollectiveError(
                    "DB_BUSY", "board is busy; retry after rereading", True
                ) from exc
            raise
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _session(
        self, db: sqlite3.Connection, token: str, vendor: str | None = None
    ) -> sqlite3.Row:
        if not token:
            raise CollectiveError(
                "IDENTITY_UNAVAILABLE", "this mutation requires hook-injected identity"
            )
        row = db.execute("SELECT * FROM sessions WHERE context_token=?", (token,)).fetchone()
        if row is None or (vendor is not None and row["vendor"] != vendor):
            raise CollectiveError(
                "IDENTITY_UNAVAILABLE", "identity token is unknown or for another client"
            )
        return row

    def _active(self, row: sqlite3.Row, now: int, *, goal: bool = True) -> None:
        if row["status"] != "active":
            raise CollectiveError("SESSION_CLOSED", "session is closed; register to reopen")
        if goal and not row["goal"]:
            raise CollectiveError(
                "GOAL_REQUIRED", "register a goal before substantive board changes"
            )
        if now - row["last_heartbeat"] >= SESSION_STALE_S:
            raise CollectiveError("WORKER_UNAVAILABLE", "session is stale; heartbeat and reread")

    def _touch(self, db: sqlite3.Connection, actor_id: str, now: int) -> list[int]:
        row = db.execute("SELECT * FROM sessions WHERE id=?", (actor_id,)).fetchone()
        if row["status"] != "active":
            return []
        db.execute(
            "UPDATE sessions SET last_heartbeat=max(last_heartbeat,?) WHERE id=?", (now, actor_id)
        )
        attempts = db.execute(
            "SELECT a.*,r.execution_timeout_s FROM attempts a JOIN requests r ON r.id=a.request_id "
            "WHERE a.worker_id=? AND a.state IN ('assigned','running')",
            (actor_id,),
        ).fetchall()
        orphaned: list[int] = []
        for attempt in attempts:
            timed_out = attempt["state"] == "running" and now >= (
                attempt["started_at"] + attempt["execution_timeout_s"]
            )
            if attempt["lease_expires_at"] <= now or timed_out:
                orphaned.append(attempt["id"])
                continue
            if attempt["state"] == "running":
                lease = RUNNER_LEASE_S if row["actor_type"] == "worker" else INTERACTIVE_LEASE_S
                db.execute(
                    "UPDATE attempts SET lease_expires_at=? WHERE id=?",
                    (now + lease, attempt["id"]),
                )
        db.execute(
            "UPDATE claims SET expires_at=? WHERE owner_id=? AND released_at IS NULL AND expires_at>?",
            (now + INTERACTIVE_LEASE_S, actor_id, now),
        )
        return orphaned

    @staticmethod
    def _hash(method: str, data: Json) -> str:
        payload = json.dumps(
            [method, data], sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return hashlib.sha256(payload.encode()).hexdigest()

    def _replay(
        self, db: sqlite3.Connection, actor_id: str, operation_id: str, method: str, data: Json
    ) -> Json | None:
        validate_op_id(operation_id)
        digest = self._hash(method, data)
        row = db.execute(
            "SELECT method,input_hash,response_json FROM operations WHERE actor_id=? AND op_id=?",
            (actor_id, operation_id),
        ).fetchone()
        if row is None:
            return None
        if row["method"] != method or row["input_hash"] != digest:
            raise CollectiveError(
                "IDEMPOTENCY_CONFLICT", "operation key was used with different input"
            )
        result = json.loads(row["response_json"])
        result["replayed"] = True
        return result

    def _record(
        self,
        db: sqlite3.Connection,
        actor_id: str,
        operation_id: str,
        method: str,
        data: Json,
        result: Json,
        now: int,
    ) -> Json:
        db.execute(
            "INSERT INTO operations VALUES (?,?,?,?,?,?)",
            (
                actor_id,
                operation_id,
                method,
                self._hash(method, data),
                json.dumps(result, separators=(",", ":"), sort_keys=True),
                now,
            ),
        )
        return result

    @staticmethod
    def _message(
        db: sqlite3.Connection,
        *,
        now: int,
        kind: str,
        body: str,
        sender: str | None,
        thread_id: int | None = None,
        source: str = "service",
        ref: str | None = None,
        reply_to: int | None = None,
        event_key: str | None = None,
    ) -> int:
        cursor = db.execute(
            "INSERT INTO messages(thread_id,sender_id,kind,body,ref,reply_to,source,event_key,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (thread_id, sender, kind, body, ref, reply_to, source, event_key, now),
        )
        return int(cursor.lastrowid)

    def ensure_interactive(self, vendor: str, native_id: str, worktree: str) -> Json:
        validate_native_id(native_id)
        state = observe_worktree(worktree, self.repository.common_git_dir)
        actor_id = session_id(self.repository.repo_id, vendor, native_id)
        now = self.now()
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM sessions WHERE vendor=? AND native_id=?", (vendor, native_id)
            ).fetchone()
            if row is None:
                token = new_context_token()
                db.execute(
                    "INSERT INTO sessions(id,actor_type,vendor,native_id,context_token,worktree,branch,"
                    "head_commit,status,started_at,last_heartbeat) VALUES (?,'interactive',?,?,?,?,?,?,"
                    "'active',?,?)",
                    (
                        actor_id,
                        vendor,
                        native_id,
                        token,
                        state["worktree"],
                        state["branch"],
                        state["head_commit"],
                        now,
                        now,
                    ),
                )
                self._message(
                    db,
                    now=now,
                    kind="lifecycle",
                    body="Session started; goal registration pending.",
                    sender=actor_id,
                    event_key=f"start:{actor_id}",
                )
            else:
                token = row["context_token"]
                if row["status"] == "active":
                    db.execute(
                        "UPDATE sessions SET last_heartbeat=max(last_heartbeat,?) WHERE id=?",
                        (now, row["id"]),
                    )
            return {
                "session_id": actor_id,
                "context_token": token,
                "goal_pending": not bool(row and row["goal"]),
                "run_number": row["run_number"] if row else 1,
            }

    def resolve_token(self, vendor: str, native_id: str) -> str:
        validate_native_id(native_id)
        with connect_write(self.path) as db:
            row = db.execute(
                "SELECT context_token FROM sessions WHERE vendor=? AND native_id=?",
                (vendor, native_id),
            ).fetchone()
        if row is None:
            raise CollectiveError(
                "IDENTITY_UNAVAILABLE", "SessionStart has not registered this identity"
            )
        return str(row[0])

    def register(
        self,
        token: str,
        vendor: str,
        *,
        goal: str,
        capabilities: list[str],
        accepting_work: bool,
        operation_id: str,
        worktree: str | None = None,
    ) -> Json:
        goal = text(goal, "goal", 500)
        if not isinstance(capabilities, list) or not set(capabilities) <= CAPABILITIES:
            raise invalid("capabilities must use code, review, or research_web; omit if none fit")
        state = observe_worktree(
            worktree or os.fspath(self.repository.worktree), self.repository.common_git_dir
        )
        data = {
            "goal": goal,
            "capabilities": sorted(set(capabilities)),
            "accepting_work": bool(accepting_work),
            "worktree": worktree,
        }
        now = self.now()
        with self._transaction() as db:
            actor = self._session(db, token, vendor)
            replay = self._replay(db, actor["id"], operation_id, "board_register", data)
            if replay:
                return replay
            active_work = db.execute(
                "SELECT 1 FROM attempts WHERE worker_id=? AND state IN ('assigned','running')",
                (actor["id"],),
            ).fetchone()
            if state["worktree"] != actor["worktree"] and active_work:
                raise CollectiveError(
                    "WORK_ACTIVE", "cannot rebind worktree while owning active work"
                )
            reopening = actor["status"] == "closed"
            if state["worktree"] != actor["worktree"]:
                db.execute(
                    "UPDATE claims SET released_at=? WHERE owner_id=? AND released_at IS NULL",
                    (now, actor["id"]),
                )
            run_number = actor["run_number"] + 1 if reopening else actor["run_number"]
            db.execute(
                "UPDATE sessions SET goal=?,capabilities_json=?,accepting_work=?,status='active',"
                "closed_at=NULL,run_number=?,worktree=?,branch=?,head_commit=?,last_heartbeat=? WHERE id=?",
                (
                    goal,
                    json.dumps(data["capabilities"]),
                    int(accepting_work),
                    run_number,
                    state["worktree"],
                    state["branch"],
                    state["head_commit"],
                    now,
                    actor["id"],
                ),
            )
            if reopening:
                self._message(
                    db,
                    now=now,
                    kind="lifecycle",
                    body=f"Session reopened for run {run_number}.",
                    sender=actor["id"],
                    event_key=f"reopen:{actor['id']}:{run_number}",
                )
            result = {
                "session_id": actor["id"],
                "goal": goal,
                "worktree": state["worktree"],
                "run_number": run_number,
            }
            return self._record(db, actor["id"], operation_id, "board_register", data, result, now)

    def post(
        self, token: str, vendor: str, *, operation_id: str, kind: str, body: str, **options: Any
    ) -> Json:
        if kind not in PUBLIC_MESSAGE_KINDS:
            raise invalid("kind is not a public message kind")
        body = text(body, "body", 4000, byte_maximum=12 * 1024)
        ref = options.get("ref")
        if ref is not None:
            ref = text(ref, "ref", 2048)
        if kind == "commit":
            if ref is None or len(ref) not in {40, 64}:
                raise invalid("commit posts require a full Git object id in ref")
            try:
                subprocess.run(
                    [
                        "git",
                        "-C",
                        os.fspath(self.repository.worktree),
                        "cat-file",
                        "-e",
                        f"{ref}^{{commit}}",
                    ],
                    check=True,
                    capture_output=True,
                    timeout=2,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise invalid("ref is not a commit in the enrolled repository") from exc
        data = {"kind": kind, "body": body, **options}
        now = self.now()
        with self._transaction() as db:
            actor = self._session(db, token, vendor)
            self._active(actor, now)
            replay = self._replay(db, actor["id"], operation_id, "board_post", data)
            if replay:
                return replay
            if kind == "commit":
                existing_commit = db.execute(
                    "SELECT id,thread_id FROM messages WHERE kind='commit' AND ref=?", (ref,)
                ).fetchone()
                if existing_commit:
                    result = {
                        "message_id": existing_commit["id"],
                        "thread_id": existing_commit["thread_id"],
                        "recipient_count": 0,
                    }
                    return self._record(
                        db,
                        actor["id"],
                        operation_id,
                        "board_post",
                        data,
                        result,
                        now,
                    )
            thread_id = options.get("thread_id")
            subject = options.get("subject")
            reply_to = options.get("reply_to")
            if kind == "question" and thread_id is None:
                subject = text(subject, "subject", 200)
                thread_id = db.execute(
                    "INSERT INTO threads(subject,created_by,created_at) VALUES (?,?,?)",
                    (subject, actor["id"], now),
                ).lastrowid
            if kind == "reply" and thread_id is None:
                raise invalid("reply requires thread_id")
            if (
                thread_id is not None
                and not db.execute("SELECT 1 FROM threads WHERE id=?", (thread_id,)).fetchone()
            ):
                raise CollectiveError("NOT_FOUND", "thread does not exist")
            if reply_to is not None:
                parent = db.execute(
                    "SELECT thread_id FROM messages WHERE id=?", (reply_to,)
                ).fetchone()
                if parent is None or parent["thread_id"] != thread_id:
                    raise invalid("reply_to must name a message in the same thread")
            message_id = self._message(
                db,
                now=now,
                kind=kind,
                body=body,
                sender=actor["id"],
                thread_id=thread_id,
                source="agent",
                ref=ref,
                reply_to=reply_to,
            )
            recipients = self._recipients(db, actor["id"], options.get("to"), thread_id, now)
            ack_required = bool(options.get("ack_required", False))
            if options.get("to") == "broadcast" and ack_required:
                raise invalid("broadcast cannot require acknowledgment")
            db.executemany(
                "INSERT INTO deliveries(message_id,recipient_id,ack_required) VALUES (?,?,?)",
                [(message_id, recipient, int(ack_required)) for recipient in recipients],
            )
            self._touch(db, actor["id"], now)
            result = {
                "message_id": message_id,
                "thread_id": thread_id,
                "recipient_count": len(recipients),
            }
            return self._record(db, actor["id"], operation_id, "board_post", data, result, now)

    @staticmethod
    def _recipients(
        db: sqlite3.Connection, sender: str, target: Any, thread_id: int | None, now: int
    ) -> list[str]:
        if target is None and thread_id is None:
            return []
        if target == "broadcast":
            return [
                row[0]
                for row in db.execute(
                    "SELECT id FROM sessions WHERE id<>? AND status='active' AND ?-last_heartbeat<?",
                    (sender, now, SESSION_STALE_S),
                )
            ]
        if target is None:
            rows = db.execute(
                "SELECT created_by AS id FROM threads WHERE id=? UNION SELECT sender_id FROM messages WHERE thread_id=? "
                "UNION SELECT d.recipient_id FROM deliveries d JOIN messages m ON m.id=d.message_id WHERE m.thread_id=?",
                (thread_id, thread_id, thread_id),
            )
            return [row[0] for row in rows if row[0] and row[0] != sender]
        if not isinstance(target, list) or len(target) > 20 or len(set(target)) != len(target):
            raise invalid("to must be broadcast or a unique list of at most 20 session ids")
        for recipient in target:
            row = db.execute(
                "SELECT status,last_heartbeat FROM sessions WHERE id=?", (recipient,)
            ).fetchone()
            if (
                row is None
                or row["status"] != "active"
                or now - row["last_heartbeat"] >= SESSION_STALE_S
            ):
                raise CollectiveError(
                    "WORKER_UNAVAILABLE", f"recipient is unknown, closed, or stale: {recipient}"
                )
        return target

    def acknowledge(
        self, token: str, vendor: str, message_ids: list[int], operation_id: str
    ) -> Json:
        if not isinstance(message_ids, list) or not 1 <= len(message_ids) <= 50:
            raise invalid("message_ids must contain 1 to 50 ids")
        data = {"message_ids": message_ids}
        now = self.now()
        with self._transaction() as db:
            actor = self._session(db, token, vendor)
            self._active(actor, now)
            replay = self._replay(db, actor["id"], operation_id, "board_ack", data)
            if replay:
                return replay
            found = db.execute(
                f"SELECT message_id FROM deliveries WHERE recipient_id=? AND message_id IN ({','.join('?' for _ in message_ids)})",
                (actor["id"], *message_ids),
            ).fetchall()
            if {row[0] for row in found} != set(message_ids):
                raise CollectiveError(
                    "NOT_AUTHORIZED", "all messages must be addressed to the caller"
                )
            db.executemany(
                "UPDATE deliveries SET delivered_at=coalesce(delivered_at,?),acknowledged_at=coalesce(acknowledged_at,?) WHERE recipient_id=? AND message_id=?",
                [(now, now, actor["id"], message_id) for message_id in message_ids],
            )
            result = {"acknowledged": len(message_ids)}
            return self._record(db, actor["id"], operation_id, "board_ack", data, result, now)

    def request(
        self, token: str, vendor: str, *, operation_id: str, action: str, **args: Any
    ) -> Json:
        data = {"action": action, **args}
        now = self.now()
        if action == "create":
            capability = args.get("capability")
            if capability not in CAPABILITIES:
                raise invalid("unknown request capability")
            brief = text(args.get("brief"), "brief", 8000, byte_maximum=12 * 1024)
            deliverable = text(args.get("deliverable"), "deliverable", 1000)
            scope_json = validate_scope(args.get("scope"), capability)
            offer_window = args.get("offer_window_s", 3600)
            execution_timeout = args.get("execution_timeout_s", 600)
            if not isinstance(offer_window, int) or not 60 <= offer_window <= 86400:
                raise invalid("offer_window_s must be between 60 and 86400")
            if not isinstance(execution_timeout, int) or not 30 <= execution_timeout <= 1800:
                raise invalid("execution_timeout_s must be between 30 and 1800")
        with self._transaction() as db:
            actor = self._session(db, token, vendor)
            self._active(actor, now)
            replay = self._replay(db, actor["id"], operation_id, "board_request", data)
            if replay:
                return replay
            if action == "create":
                thread_id = args.get("thread_id")
                if thread_id is None:
                    subject = text(args.get("subject"), "subject", 200)
                    thread_id = db.execute(
                        "INSERT INTO threads(subject,created_by,created_at) VALUES (?,?,?)",
                        (subject, actor["id"], now),
                    ).lastrowid
                elif not db.execute("SELECT 1 FROM threads WHERE id=?", (thread_id,)).fetchone():
                    raise CollectiveError("NOT_FOUND", "thread does not exist")
                request_id = db.execute(
                    "INSERT INTO requests(thread_id,requester_id,capability,brief,deliverable,scope_json,"
                    "status,offer_deadline,execution_timeout_s,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,'open',?,?,?,?)",
                    (
                        thread_id,
                        actor["id"],
                        capability,
                        brief,
                        deliverable,
                        scope_json,
                        now + offer_window,
                        execution_timeout,
                        now,
                        now,
                    ),
                ).lastrowid
                message_id = self._message(
                    db,
                    now=now,
                    kind="request",
                    body=brief,
                    sender=actor["id"],
                    thread_id=thread_id,
                    event_key=f"request:{request_id}:1",
                )
                result = {
                    "request_id": request_id,
                    "thread_id": thread_id,
                    "message_id": message_id,
                    "status": "open",
                    "revision": 1,
                    "generation": 0,
                    "offer_deadline": now + offer_window,
                }
            else:
                request_id = args.get("request_id")
                expected = args.get("expected_revision")
                row = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
                if row is None:
                    raise CollectiveError("NOT_FOUND", "request does not exist")
                if row["requester_id"] != actor["id"]:
                    raise CollectiveError(
                        "NOT_AUTHORIZED", "only the requester can change this request"
                    )
                self._revision(row, expected)
                reason = (
                    text(args.get("reason"), "reason", 4000)
                    if action in {"pause", "resume", "cancel"}
                    else None
                )
                result = self._request_transition(db, actor["id"], row, action, args, reason, now)
            self._touch(db, actor["id"], now)
            return self._record(db, actor["id"], operation_id, "board_request", data, result, now)

    @staticmethod
    def _revision(row: sqlite3.Row, expected: Any) -> None:
        if expected != row["revision"]:
            raise CollectiveError(
                "REVISION_CONFLICT",
                "request changed; reread before retrying",
                data={
                    "request_id": row["id"],
                    "revision": row["revision"],
                    "status": row["status"],
                    "control": row["control"],
                },
            )

    def _request_transition(
        self,
        db: sqlite3.Connection,
        actor_id: str,
        row: sqlite3.Row,
        action: str,
        args: Json,
        reason: str | None,
        now: int,
    ) -> Json:
        status, revision = row["status"], row["revision"]
        if status in TERMINAL:
            raise CollectiveError("INVALID_STATE", "terminal requests cannot be changed")
        if action == "pause":
            if status == "open":
                db.execute(
                    "UPDATE requests SET status='paused',revision=revision+1,updated_at=? WHERE id=?",
                    (now, row["id"]),
                )
                db.execute(
                    "UPDATE offers SET status='not_selected' WHERE request_id=? AND generation=? AND status='offered'",
                    (row["id"], row["generation"]),
                )
                next_status, control = "paused", "none"
            elif status in EXECUTING:
                if row["control"] == "cancel":
                    raise CollectiveError("CONTROL_PENDING", "cancellation is already pending")
                db.execute(
                    "UPDATE requests SET control='pause',revision=revision+1,updated_at=? WHERE id=?",
                    (now, row["id"]),
                )
                next_status, control = status, "pause"
            else:
                raise CollectiveError("INVALID_STATE", "request cannot be paused from this state")
        elif action == "resume":
            if status != "paused":
                raise CollectiveError("INVALID_STATE", "only paused requests can resume")
            if now >= row["offer_deadline"]:
                raise CollectiveError(
                    "OFFER_WINDOW_CLOSED", "offer deadline passed; create a new request"
                )
            db.execute(
                "UPDATE requests SET status='open',control='none',current_attempt_id=NULL,generation=generation+1,revision=revision+1,updated_at=? WHERE id=?",
                (now, row["id"]),
            )
            next_status, control = "open", "none"
        elif action == "cancel":
            if status in {"open", "paused", "result_ready"}:
                db.execute(
                    "UPDATE requests SET status='cancelled',control='none',revision=revision+1,updated_at=? WHERE id=?",
                    (now, row["id"]),
                )
                if row["current_attempt_id"]:
                    db.execute(
                        "UPDATE attempts SET state='cancelled',finished_at=? WHERE id=? AND state='result_ready'",
                        (now, row["current_attempt_id"]),
                    )
                next_status, control = "cancelled", "none"
            elif status in EXECUTING:
                db.execute(
                    "UPDATE requests SET control='cancel',revision=revision+1,updated_at=? WHERE id=?",
                    (now, row["id"]),
                )
                next_status, control = status, "cancel"
            else:
                raise CollectiveError(
                    "INVALID_STATE", "request cannot be cancelled from this state"
                )
        elif action in {"accept_result", "reject_result"}:
            if status != "result_ready" or args.get("attempt_id") != row["current_attempt_id"]:
                raise CollectiveError("STALE_ATTEMPT", "result is not the current ready attempt")
            review = text(args.get("review"), "review", 4000)
            next_status = "succeeded" if action == "accept_result" else "failed"
            db.execute(
                "UPDATE requests SET status=?,revision=revision+1,updated_at=? WHERE id=?",
                (next_status, now, row["id"]),
            )
            db.execute(
                "UPDATE attempts SET state=? WHERE id=?", (next_status, row["current_attempt_id"])
            )
            self._message(
                db,
                now=now,
                kind="state",
                body=review,
                sender=actor_id,
                thread_id=row["thread_id"],
                event_key=f"{action}:{row['id']}:{revision + 1}",
            )
            control = "none"
        else:
            raise invalid("unknown board_request action")
        if action in {"pause", "resume", "cancel"}:
            self._message(
                db,
                now=now,
                kind="control",
                body=reason or action,
                sender=actor_id,
                thread_id=row["thread_id"],
                event_key=f"{action}:{row['id']}:{revision + 1}",
            )
        return {
            "request_id": row["id"],
            "status": next_status,
            "control": control,
            "revision": revision + 1,
        }

    def offer(
        self,
        token: str,
        vendor: str,
        *,
        request_id: int,
        action: str,
        operation_id: str,
        body: str | None = None,
    ) -> Json:
        if action not in {"offer", "withdraw"}:
            raise invalid("offer action must be offer or withdraw")
        if action == "offer":
            body = text(body, "body", 4000)
        data = {"request_id": request_id, "action": action, "body": body}
        now = self.now()
        with self._transaction() as db:
            actor = self._session(db, token, vendor)
            self._active(actor, now)
            replay = self._replay(db, actor["id"], operation_id, "board_offer", data)
            if replay:
                return replay
            request = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if request is None:
                raise CollectiveError("NOT_FOUND", "request does not exist")
            if request["status"] != "open":
                raise CollectiveError("INVALID_STATE", "request is not open")
            if now >= request["offer_deadline"]:
                raise CollectiveError("OFFER_WINDOW_CLOSED", "offer deadline has passed")
            if request["requester_id"] == actor["id"]:
                raise CollectiveError("NOT_AUTHORIZED", "requester cannot offer on its own request")
            capabilities = set(json.loads(actor["capabilities_json"]))
            if not actor["accepting_work"] or request["capability"] not in capabilities:
                raise CollectiveError(
                    "WORKER_UNAVAILABLE", "caller is not accepting this capability"
                )
            existing = db.execute(
                "SELECT * FROM offers WHERE request_id=? AND worker_id=? AND generation=?",
                (request_id, actor["id"], request["generation"]),
            ).fetchone()
            if action == "offer":
                if existing:
                    raise CollectiveError(
                        "INVALID_STATE", "worker already offered in this generation"
                    )
                offer_id = db.execute(
                    "INSERT INTO offers(request_id,worker_id,generation,body,status,created_at) VALUES (?,?,?,?,'offered',?)",
                    (request_id, actor["id"], request["generation"], body, now),
                ).lastrowid
                self._message(
                    db,
                    now=now,
                    kind="offer",
                    body=body or "Offer",
                    sender=actor["id"],
                    thread_id=request["thread_id"],
                )
                status = "offered"
            else:
                if existing is None or existing["status"] != "offered":
                    raise CollectiveError("INVALID_STATE", "there is no current offer to withdraw")
                offer_id = existing["id"]
                db.execute("UPDATE offers SET status='withdrawn' WHERE id=?", (offer_id,))
                status = "withdrawn"
            self._touch(db, actor["id"], now)
            result = {
                "request_id": request_id,
                "offer_id": offer_id,
                "status": status,
                "generation": request["generation"],
            }
            return self._record(db, actor["id"], operation_id, "board_offer", data, result, now)

    def award(
        self,
        token: str,
        vendor: str,
        *,
        request_id: int,
        offer_id: int,
        expected_revision: int,
        operation_id: str,
    ) -> Json:
        data = {
            "request_id": request_id,
            "offer_id": offer_id,
            "expected_revision": expected_revision,
        }
        now = self.now()
        with self._transaction() as db:
            actor = self._session(db, token, vendor)
            self._active(actor, now)
            replay = self._replay(db, actor["id"], operation_id, "board_award", data)
            if replay:
                return replay
            request = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if request is None:
                raise CollectiveError("NOT_FOUND", "request does not exist")
            if request["requester_id"] != actor["id"]:
                raise CollectiveError("NOT_AUTHORIZED", "only requester can award")
            self._revision(request, expected_revision)
            if request["status"] != "open":
                raise CollectiveError("INVALID_STATE", "request is not open")
            if now >= request["offer_deadline"]:
                raise CollectiveError("OFFER_WINDOW_CLOSED", "offer deadline has passed")
            offer = db.execute("SELECT * FROM offers WHERE id=?", (offer_id,)).fetchone()
            if (
                offer is None
                or offer["request_id"] != request_id
                or offer["generation"] != request["generation"]
                or offer["status"] != "offered"
            ):
                raise CollectiveError("WORKER_UNAVAILABLE", "offer is not awardable")
            worker = db.execute(
                "SELECT * FROM sessions WHERE id=?", (offer["worker_id"],)
            ).fetchone()
            capabilities = set(json.loads(worker["capabilities_json"]))
            if (
                worker["status"] != "active"
                or now - worker["last_heartbeat"] >= SESSION_STALE_S
                or not worker["accepting_work"]
                or request["capability"] not in capabilities
            ):
                raise CollectiveError(
                    "WORKER_UNAVAILABLE", "worker is closed, stale, unavailable, or incapable"
                )
            if db.execute(
                "SELECT 1 FROM attempts WHERE worker_id=? AND state IN ('assigned','running')",
                (worker["id"],),
            ).fetchone():
                raise CollectiveError(
                    "WORKER_UNAVAILABLE", "worker already owns an executing attempt"
                )
            runner_run_id, budget = worker["runner_run_id"], 0
            if runner_run_id:
                run = db.execute(
                    "SELECT * FROM runner_runs WHERE id=?", (runner_run_id,)
                ).fetchone()
                if run["status"] != "active" or now - run["last_heartbeat"] >= RUNNER_LEASE_S:
                    raise CollectiveError("WORKER_UNAVAILABLE", "runner is not healthy")
                budget = run["job_cents"]
                updated = db.execute(
                    "UPDATE runner_runs SET reserved_cents=reserved_cents+? WHERE id=? AND reserved_cents+?<=authorized_cents",
                    (budget, runner_run_id, budget),
                )
                if updated.rowcount != 1:
                    raise CollectiveError("BUDGET_UNAVAILABLE", "runner budget is exhausted")
            generation = request["generation"] + 1
            attempt_id = db.execute(
                "INSERT INTO attempts(request_id,generation,offer_id,worker_id,runner_run_id,state,assigned_at,lease_expires_at,budget_cents) VALUES (?,?,?,?,?,'assigned',?,?,?)",
                (
                    request_id,
                    generation,
                    offer_id,
                    worker["id"],
                    runner_run_id,
                    now,
                    now + ASSIGNED_LEASE_S,
                    budget,
                ),
            ).lastrowid
            db.execute(
                "UPDATE requests SET status='assigned',generation=?,revision=revision+1,current_attempt_id=?,updated_at=? WHERE id=?",
                (generation, attempt_id, now, request_id),
            )
            db.execute(
                "UPDATE offers SET status=CASE WHEN id=? THEN 'selected' ELSE 'not_selected' END WHERE request_id=? AND generation=? AND status='offered'",
                (offer_id, request_id, request["generation"]),
            )
            message_id = self._message(
                db,
                now=now,
                kind="assignment",
                body=f"Offer {offer_id} awarded to worker {worker['id']}.",
                sender=actor["id"],
                thread_id=request["thread_id"],
                event_key=f"award:{request_id}:{request['revision'] + 1}",
            )
            db.execute(
                "INSERT INTO deliveries(message_id,recipient_id,ack_required) VALUES (?,?,1)",
                (message_id, worker["id"]),
            )
            result = {
                "request_id": request_id,
                "attempt_id": attempt_id,
                "worker_id": worker["id"],
                "status": "assigned",
                "revision": request["revision"] + 1,
                "generation": generation,
            }
            return self._record(db, actor["id"], operation_id, "board_award", data, result, now)

    def task(
        self,
        token: str,
        vendor: str,
        *,
        attempt_id: int,
        action: str,
        expected_revision: int,
        operation_id: str,
        body: str | None = None,
    ) -> Json:
        if action not in {"start", "progress", "result", "fail", "ack_pause", "ack_cancel"}:
            raise invalid("unknown task action")
        if action != "start":
            body = text(body, "body", 8000 if action == "result" else 4000, byte_maximum=12 * 1024)
        data = {
            "attempt_id": attempt_id,
            "action": action,
            "expected_revision": expected_revision,
            "body": body,
        }
        now = self.now()
        with self._transaction() as db:
            actor = self._session(db, token, vendor)
            self._active(actor, now)
            replay = self._replay(db, actor["id"], operation_id, "board_task", data)
            if replay:
                return replay
            attempt = db.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            if attempt is None:
                raise CollectiveError("NOT_FOUND", "attempt does not exist")
            request = db.execute(
                "SELECT * FROM requests WHERE id=?", (attempt["request_id"],)
            ).fetchone()
            if attempt["worker_id"] != actor["id"]:
                raise CollectiveError(
                    "NOT_AUTHORIZED", "only the selected worker can change this attempt"
                )
            if (
                request["current_attempt_id"] != attempt_id
                or request["generation"] != attempt["generation"]
            ):
                raise CollectiveError("STALE_ATTEMPT", "attempt is no longer current")
            self._revision(request, expected_revision)
            if attempt["lease_expires_at"] <= now:
                raise CollectiveError(
                    "STALE_ATTEMPT", "attempt lease expired; operator recovery is required"
                )
            if request["control"] != "none" and action not in {"ack_pause", "ack_cancel"}:
                raise CollectiveError(
                    "CONTROL_PENDING", f"{request['control']} is pending; stop and acknowledge"
                )
            revision = request["revision"] + 1
            if action == "start":
                if attempt["state"] != "assigned" or request["status"] != "assigned":
                    raise CollectiveError(
                        "INVALID_STATE", "only a current assigned attempt can start"
                    )
                lease = RUNNER_LEASE_S if actor["actor_type"] == "worker" else INTERACTIVE_LEASE_S
                db.execute(
                    "UPDATE attempts SET state='running',started_at=?,lease_expires_at=? WHERE id=?",
                    (now, now + lease, attempt_id),
                )
                db.execute(
                    "UPDATE requests SET status='running',revision=?,updated_at=? WHERE id=?",
                    (revision, now, request["id"]),
                )
                next_state = "running"
                message_body, kind = "Worker explicitly started the awarded attempt.", "state"
            elif action == "progress":
                if attempt["state"] != "running":
                    raise CollectiveError("INVALID_STATE", "progress requires a running attempt")
                message_id = self._message(
                    db,
                    now=now,
                    kind="progress",
                    body=body or "Progress",
                    sender=actor["id"],
                    thread_id=request["thread_id"],
                )
                self._touch(db, actor["id"], now)
                result = {
                    "request_id": request["id"],
                    "attempt_id": attempt_id,
                    "status": "running",
                    "revision": request["revision"],
                    "message_id": message_id,
                }
                return self._record(db, actor["id"], operation_id, "board_task", data, result, now)
            elif action == "result":
                if attempt["state"] != "running" or request["status"] != "running":
                    raise CollectiveError("INVALID_STATE", "result requires a running attempt")
                message_id = self._message(
                    db,
                    now=now,
                    kind="result",
                    body=body or "Result",
                    sender=actor["id"],
                    thread_id=request["thread_id"],
                    event_key=f"result:{request['id']}:{revision}",
                )
                db.execute(
                    "UPDATE attempts SET state='result_ready',finished_at=?,result_message_id=? WHERE id=?",
                    (now, message_id, attempt_id),
                )
                db.execute(
                    "UPDATE requests SET status='result_ready',revision=?,updated_at=? WHERE id=?",
                    (revision, now, request["id"]),
                )
                self._release_attempt(db, attempt_id, now)
                db.execute(
                    "INSERT INTO deliveries(message_id,recipient_id,ack_required) VALUES (?,?,1)",
                    (message_id, request["requester_id"]),
                )
                next_state, message_body, kind = "result_ready", None, None
            elif action == "fail":
                if attempt["state"] not in EXECUTING:
                    raise CollectiveError("INVALID_STATE", "only assigned or running work can fail")
                db.execute(
                    "UPDATE attempts SET state='failed',finished_at=? WHERE id=?", (now, attempt_id)
                )
                db.execute(
                    "UPDATE requests SET status='failed',revision=?,updated_at=? WHERE id=?",
                    (revision, now, request["id"]),
                )
                self._release_attempt(db, attempt_id, now)
                next_state, message_body, kind = "failed", body, "state"
            else:
                wanted = "pause" if action == "ack_pause" else "cancel"
                if request["control"] != wanted or attempt["state"] not in EXECUTING:
                    raise CollectiveError("INVALID_STATE", f"no {wanted} control is pending")
                next_state = "paused" if wanted == "pause" else "cancelled"
                db.execute(
                    "UPDATE attempts SET state=?,finished_at=? WHERE id=?",
                    (next_state, now, attempt_id),
                )
                db.execute(
                    "UPDATE requests SET status=?,control='none',revision=?,updated_at=? WHERE id=?",
                    (next_state, revision, now, request["id"]),
                )
                self._release_attempt(db, attempt_id, now)
                message_body, kind = body, "state"
            if kind and message_body:
                self._message(
                    db,
                    now=now,
                    kind=kind,
                    body=message_body,
                    sender=actor["id"],
                    thread_id=request["thread_id"],
                    event_key=f"{action}:{request['id']}:{revision}",
                )
            self._touch(db, actor["id"], now)
            result = {
                "request_id": request["id"],
                "attempt_id": attempt_id,
                "status": next_state,
                "revision": revision,
            }
            return self._record(db, actor["id"], operation_id, "board_task", data, result, now)

    @staticmethod
    def _release_attempt(db: sqlite3.Connection, attempt_id: int, now: int) -> None:
        db.execute(
            "UPDATE claims SET released_at=? WHERE attempt_id=? AND released_at IS NULL",
            (now, attempt_id),
        )

    def claim(
        self,
        token: str,
        vendor: str,
        *,
        requested: list[dict],
        operation_id: str,
        attempt_id: int | None = None,
    ) -> Json:
        wanted = resources(requested)
        data = {
            "resources": [{"scope": scope, "target": target} for scope, target in wanted],
            "attempt_id": attempt_id,
        }
        now = self.now()
        with self._transaction() as db:
            actor = self._session(db, token, vendor)
            self._active(actor, now)
            replay = self._replay(db, actor["id"], operation_id, "board_claim", data)
            if replay:
                return replay
            if attempt_id is not None:
                attempt = db.execute(
                    "SELECT a.*,r.current_attempt_id FROM attempts a JOIN requests r ON r.id=a.request_id WHERE a.id=?",
                    (attempt_id,),
                ).fetchone()
                if (
                    attempt is None
                    or attempt["worker_id"] != actor["id"]
                    or attempt["current_attempt_id"] != attempt_id
                    or attempt["state"] not in EXECUTING
                ):
                    raise CollectiveError(
                        "STALE_ATTEMPT", "claim attempt is not current owned work"
                    )
            active = db.execute(
                "SELECT c.*,s.status,s.last_heartbeat FROM claims c JOIN sessions s ON s.id=c.owner_id WHERE c.released_at IS NULL"
            ).fetchall()
            conflicts: list[Json] = []
            effective_claims: dict[int, bool] = {}
            for claim in active:
                effective = (
                    claim["expires_at"] > now
                    and claim["status"] == "active"
                    and now - claim["last_heartbeat"] < SESSION_STALE_S
                )
                if effective and claim["attempt_id"] is not None:
                    claim_attempt = db.execute(
                        "SELECT a.state,a.lease_expires_at,r.current_attempt_id "
                        "FROM attempts a JOIN requests r ON r.id=a.request_id WHERE a.id=?",
                        (claim["attempt_id"],),
                    ).fetchone()
                    effective = bool(
                        claim_attempt
                        and claim_attempt["state"] in EXECUTING
                        and claim_attempt["lease_expires_at"] > now
                        and claim_attempt["current_attempt_id"] == claim["attempt_id"]
                    )
                effective_claims[claim["id"]] = effective
                if not effective or claim["owner_id"] == actor["id"]:
                    continue
                for scope, target in wanted:
                    if overlaps(claim["scope"], claim["target"], scope, target):
                        conflicts.append(
                            {
                                "owner_id": claim["owner_id"],
                                "scope": claim["scope"],
                                "target": claim["target"],
                            }
                        )
                        break
            if conflicts:
                result = {
                    "granted": False,
                    "conflict_count": len(conflicts),
                    "conflicts": conflicts,
                }
                return self._record(db, actor["id"], operation_id, "board_claim", data, result, now)
            count = db.execute(
                "SELECT count(*) FROM claims WHERE owner_id=? AND released_at IS NULL",
                (actor["id"],),
            ).fetchone()[0]
            existing = {
                (row["scope"], row["target"]): row
                for row in active
                if row["owner_id"] == actor["id"]
            }
            new_count = sum(
                1
                for item in wanted
                if item not in existing or not effective_claims.get(existing[item]["id"], False)
            )
            if count + new_count > 200:
                raise invalid("session cannot hold more than 200 unreleased claims")
            lease = INTERACTIVE_LEASE_S
            for scope, target in wanted:
                row = existing.get((scope, target))
                if row and effective_claims.get(row["id"], False):
                    if row["attempt_id"] != attempt_id:
                        raise invalid(
                            "release an effective claim before rebinding it to an attempt"
                        )
                    db.execute(
                        "UPDATE claims SET expires_at=? WHERE id=?", (now + lease, row["id"])
                    )
                else:
                    if row:
                        db.execute("UPDATE claims SET released_at=? WHERE id=?", (now, row["id"]))
                    db.execute(
                        "INSERT INTO claims(owner_id,attempt_id,scope,target,acquired_at,expires_at) VALUES (?,?,?,?,?,?)",
                        (actor["id"], attempt_id, scope, target, now, now + lease),
                    )
            self._touch(db, actor["id"], now)
            result = {
                "granted": True,
                "resources": data["resources"],
                "expires_at": now + lease,
                "conflict_count": 0,
            }
            return self._record(db, actor["id"], operation_id, "board_claim", data, result, now)

    def release(
        self,
        token: str,
        vendor: str,
        *,
        operation_id: str,
        requested: list[dict] | None = None,
        all_claims: bool = False,
    ) -> Json:
        if all_claims == (requested is not None):
            raise invalid("provide resources or all=true, exclusively")
        wanted = resources(requested) if requested is not None else []
        data = {
            "resources": [{"scope": s, "target": t} for s, t in wanted]
            if requested is not None
            else None,
            "all": all_claims,
        }
        now = self.now()
        with self._transaction() as db:
            actor = self._session(db, token, vendor)
            replay = self._replay(db, actor["id"], operation_id, "board_release", data)
            if replay:
                return replay
            if all_claims:
                cursor = db.execute(
                    "UPDATE claims SET released_at=? WHERE owner_id=? AND released_at IS NULL",
                    (now, actor["id"]),
                )
            else:
                total = 0
                for scope, target in wanted:
                    cursor = db.execute(
                        "UPDATE claims SET released_at=? WHERE owner_id=? AND scope=? AND target=? AND released_at IS NULL",
                        (now, actor["id"], scope, target),
                    )
                    total += cursor.rowcount
                cursor = type("CursorCount", (), {"rowcount": total})()
            result = {"released": cursor.rowcount}
            return self._record(db, actor["id"], operation_id, "board_release", data, result, now)

    def heartbeat(self, token: str, vendor: str) -> Json:
        now = self.now()
        with self._transaction() as db:
            actor = self._session(db, token, vendor)
            if actor["status"] != "active":
                raise CollectiveError("SESSION_CLOSED", "closed session cannot heartbeat")
            orphaned = self._touch(db, actor["id"], now)
            controls = [
                dict(row)
                for row in db.execute(
                    "SELECT id,status,control,revision,current_attempt_id FROM requests WHERE current_attempt_id IN (SELECT id FROM attempts WHERE worker_id=?) AND control<>'none'",
                    (actor["id"],),
                )
            ]
            return {
                "session_id": actor["id"],
                "orphaned_attempt_ids": orphaned,
                "pending_controls": controls,
            }

    def close(
        self,
        token: str,
        vendor: str,
        *,
        summary: str,
        operation_id: str,
        forced_session_end: bool = False,
    ) -> Json:
        summary = text(summary, "summary", 4000)
        data = {"summary": summary, "forced_session_end": forced_session_end}
        now = self.now()
        with self._transaction() as db:
            actor = self._session(db, token, vendor)
            replay = self._replay(db, actor["id"], operation_id, "board_close", data)
            if replay:
                return replay
            if actor["status"] == "closed":
                result = {"session_id": actor["id"], "status": "closed", "summary": summary}
                return self._record(db, actor["id"], operation_id, "board_close", data, result, now)
            owned = db.execute(
                "SELECT id,request_id FROM attempts WHERE worker_id=? AND state IN ('assigned','running')",
                (actor["id"],),
            ).fetchall()
            requested = db.execute(
                "SELECT id FROM requests WHERE requester_id=? AND status NOT IN ('succeeded','failed','cancelled','orphaned')",
                (actor["id"],),
            ).fetchall()
            if (owned or requested) and not forced_session_end:
                raise CollectiveError(
                    "WORK_ACTIVE", "resolve owned attempts and requested results before closing"
                )
            if forced_session_end:
                for attempt in owned:
                    db.execute(
                        "UPDATE attempts SET state='orphaned',finished_at=? WHERE id=?",
                        (now, attempt["id"]),
                    )
                    db.execute(
                        "UPDATE requests SET status='orphaned',revision=revision+1,updated_at=? WHERE id=?",
                        (now, attempt["request_id"]),
                    )
                    self._release_attempt(db, attempt["id"], now)
            db.execute(
                "UPDATE claims SET released_at=? WHERE owner_id=? AND released_at IS NULL",
                (now, actor["id"]),
            )
            db.execute(
                "UPDATE sessions SET status='closed',closed_at=?,accepting_work=0 WHERE id=?",
                (now, actor["id"]),
            )
            message_id = self._message(
                db,
                now=now,
                kind="summary",
                body=summary,
                sender=actor["id"],
                event_key=f"close:{actor['id']}:{actor['run_number']}",
            )
            result = {
                "session_id": actor["id"],
                "status": "closed",
                "message_id": message_id,
                "orphaned_attempts": len(owned) if forced_session_end else 0,
            }
            return self._record(db, actor["id"], operation_id, "board_close", data, result, now)

    def start_runner(
        self,
        *,
        backend: str,
        profile_name: str,
        profile: Json,
        model: str | None,
        slots: int,
        job_cents: int,
        authorized_cents: int,
    ) -> Json:
        if backend not in {"fake", "claude"} or not 1 <= slots <= 2:
            raise invalid("runner backend or slot count is invalid")
        if backend == "fake" and (job_cents or authorized_cents or model):
            raise invalid("fake runner must use zero budget and no model")
        if backend == "claude" and (not model or job_cents <= 0 or authorized_cents < job_cents):
            raise invalid("live runner requires model and sufficient positive budget")
        now, run_id = self.now(), uuid.uuid4().hex
        with self._transaction() as db:
            db.execute(
                "INSERT INTO runner_runs(id,backend,profile_name,profile_json,model,status,slots,job_cents,authorized_cents,started_at,last_heartbeat) VALUES (?,?,?,?,?,'active',?,?,?,?,?)",
                (
                    run_id,
                    backend,
                    profile_name,
                    json.dumps(profile, separators=(",", ":"), sort_keys=True),
                    model,
                    slots,
                    job_cents,
                    authorized_cents,
                    now,
                    now,
                ),
            )
            worker_ids = []
            for slot in range(1, slots + 1):
                worker_id = hashlib.sha256(
                    f"{self.repository.repo_id}:{run_id}:{slot}".encode()
                ).hexdigest()
                db.execute(
                    "INSERT INTO sessions(id,actor_type,vendor,runner_run_id,runner_slot,worktree,goal,capabilities_json,accepting_work,status,started_at,last_heartbeat) VALUES (?,'worker','runner',?,?,?,'Bounded public-web research worker','[\"research_web\"]',1,'active',?,?)",
                    (worker_id, run_id, slot, os.fspath(self.repository.worktree), now, now),
                )
                worker_ids.append(worker_id)
            return {"run_id": run_id, "worker_ids": worker_ids, "backend": backend, "slots": slots}

    def runner_tick(self, run_id: str, *, fake_result: Json | None = None) -> Json:
        now = self.now()
        with self._transaction() as db:
            run = db.execute("SELECT * FROM runner_runs WHERE id=?", (run_id,)).fetchone()
            if run is None or run["status"] != "active":
                raise CollectiveError("INVALID_STATE", "runner is not active")
            db.execute("UPDATE runner_runs SET last_heartbeat=? WHERE id=?", (now, run_id))
            workers = db.execute(
                "SELECT * FROM sessions WHERE runner_run_id=? ORDER BY runner_slot", (run_id,)
            ).fetchall()
            offered = started = completed = 0
            for worker in workers:
                active = db.execute(
                    "SELECT a.*,r.revision,r.thread_id,r.control,r.status AS request_status FROM attempts a JOIN requests r ON r.id=a.request_id WHERE a.worker_id=? AND a.state IN ('assigned','running')",
                    (worker["id"],),
                ).fetchone()
                if active:
                    if (
                        active["state"] == "assigned"
                        and active["control"] == "none"
                        and active["lease_expires_at"] > now
                    ):
                        db.execute(
                            "UPDATE attempts SET state='running',started_at=?,lease_expires_at=? WHERE id=?",
                            (now, now + RUNNER_LEASE_S, active["id"]),
                        )
                        db.execute(
                            "UPDATE requests SET status='running',revision=revision+1,updated_at=? WHERE id=?",
                            (now, active["request_id"]),
                        )
                        active = db.execute(
                            "SELECT a.*,r.revision,r.thread_id,r.control,r.status AS request_status FROM attempts a JOIN requests r ON r.id=a.request_id WHERE a.id=?",
                            (active["id"],),
                        ).fetchone()
                        started += 1
                    if active["state"] == "running":
                        if active["control"] in {"pause", "cancel"}:
                            state = "paused" if active["control"] == "pause" else "cancelled"
                            db.execute(
                                "UPDATE attempts SET state=?,finished_at=? WHERE id=?",
                                (state, now, active["id"]),
                            )
                            db.execute(
                                "UPDATE requests SET status=?,control='none',revision=revision+1,updated_at=? WHERE id=?",
                                (state, now, active["request_id"]),
                            )
                            self._release_attempt(db, active["id"], now)
                            completed += 1
                        elif fake_result is not None:
                            body = json.dumps(
                                fake_result, separators=(",", ":"), ensure_ascii=False
                            )
                            message_id = self._message(
                                db,
                                now=now,
                                kind="result",
                                body=body,
                                sender=worker["id"],
                                thread_id=active["thread_id"],
                                source="runner",
                                event_key=f"result:{active['request_id']}:{active['revision'] + 1}",
                            )
                            requester = db.execute(
                                "SELECT requester_id FROM requests WHERE id=?",
                                (active["request_id"],),
                            ).fetchone()[0]
                            db.execute(
                                "UPDATE attempts SET state='result_ready',finished_at=?,result_message_id=? WHERE id=?",
                                (now, message_id, active["id"]),
                            )
                            db.execute(
                                "UPDATE requests SET status='result_ready',revision=revision+1,updated_at=? WHERE id=?",
                                (now, active["request_id"]),
                            )
                            db.execute(
                                "INSERT INTO deliveries(message_id,recipient_id,ack_required) VALUES (?,?,1)",
                                (message_id, requester),
                            )
                            self._release_attempt(db, active["id"], now)
                            completed += 1
                    continue
                outstanding = db.execute(
                    "SELECT count(*) FROM offers WHERE worker_id=? AND status='offered'",
                    (worker["id"],),
                ).fetchone()[0]
                if outstanding >= 10:
                    continue
                candidates = db.execute(
                    "SELECT * FROM requests WHERE status='open' AND capability='research_web' AND offer_deadline>? ORDER BY id LIMIT ?",
                    (now, 10 - outstanding),
                ).fetchall()
                for request in candidates:
                    requested_domains = set(json.loads(request["scope_json"])["allowed_domains"])
                    profile_domains = set(json.loads(run["profile_json"]).get("domains", []))
                    if not requested_domains <= profile_domains:
                        continue
                    if db.execute(
                        "SELECT 1 FROM offers WHERE request_id=? AND worker_id=? AND generation=?",
                        (request["id"], worker["id"], request["generation"]),
                    ).fetchone():
                        continue
                    db.execute(
                        "INSERT INTO offers(request_id,worker_id,generation,body,status,created_at) VALUES (?,?,?,'Automated bounded research worker available.','offered',?)",
                        (request["id"], worker["id"], request["generation"], now),
                    )
                    offered += 1
            return {"offered": offered, "started": started, "completed": completed}

    def stop_runner(
        self, run_id: str, *, lost: bool = False, reason: str = "Runner stopped"
    ) -> Json:
        now = self.now()
        with self._transaction() as db:
            run = db.execute("SELECT * FROM runner_runs WHERE id=?", (run_id,)).fetchone()
            if run is None:
                raise CollectiveError("NOT_FOUND", "runner does not exist")
            state = "lost" if lost else "stopped"
            attempts = db.execute(
                "SELECT id,request_id FROM attempts WHERE runner_run_id=? AND state IN ('assigned','running')",
                (run_id,),
            ).fetchall()
            for attempt in attempts:
                db.execute(
                    "UPDATE attempts SET state='orphaned',finished_at=? WHERE id=?",
                    (now, attempt["id"]),
                )
                db.execute(
                    "UPDATE requests SET status='orphaned',revision=revision+1,updated_at=? WHERE id=?",
                    (now, attempt["request_id"]),
                )
                self._release_attempt(db, attempt["id"], now)
            db.execute(
                "UPDATE sessions SET status='closed',closed_at=?,accepting_work=0 WHERE runner_run_id=?",
                (now, run_id),
            )
            db.execute(
                "UPDATE runner_runs SET status=?,last_heartbeat=? WHERE id=?", (state, now, run_id)
            )
            self._message(
                db, now=now, kind="lifecycle", body=reason, sender=None, source="operator"
            )
            return {"run_id": run_id, "status": state, "orphaned_attempts": len(attempts)}

    def record_commit(
        self,
        *,
        full_hash: str,
        subject: str,
        worktree: str,
        ref: str,
        vendor: str | None = None,
        native_id: str | None = None,
    ) -> Json:
        if len(full_hash) not in {40, 64} or any(
            char not in "0123456789abcdef" for char in full_hash
        ):
            raise invalid("commit hash must be a full lowercase Git object id")
        subject = text(subject, "commit subject", 500)
        state = observe_worktree(worktree, self.repository.common_git_dir)
        now = self.now()
        with self._transaction() as db:
            existing = db.execute(
                "SELECT id,sender_id FROM messages WHERE kind='commit' AND ref=?", (full_hash,)
            ).fetchone()
            if existing:
                return {
                    "message_id": existing["id"],
                    "sender_id": existing["sender_id"],
                    "replayed": True,
                }
            sender = None
            if vendor and native_id:
                candidate = db.execute(
                    "SELECT id,worktree FROM sessions WHERE vendor=? AND native_id=? AND status='active'",
                    (vendor, native_id),
                ).fetchone()
                if candidate and candidate["worktree"] == state["worktree"]:
                    sender = candidate["id"]
            body = f"Commit {full_hash[:12]} on {ref}: {subject} (worktree {state['worktree']})"
            message_id = self._message(
                db,
                now=now,
                kind="commit",
                body=body,
                sender=sender,
                ref=full_hash,
                source="git",
                event_key=f"commit:{full_hash}",
            )
            return {"message_id": message_id, "sender_id": sender, "replayed": False}

    def recover_request(
        self, request_id: int, *, action: str, previous_stopped: bool, reason: str
    ) -> Json:
        if action not in {"reopen", "cancel"} or not previous_stopped:
            raise invalid("recovery requires reopen|cancel and --previous-stopped attestation")
        reason = text(reason, "reason", 4000)
        now = self.now()
        with self._transaction() as db:
            request = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if request is None:
                raise CollectiveError("NOT_FOUND", "request does not exist")
            attempt = None
            if request["current_attempt_id"]:
                attempt = db.execute(
                    "SELECT * FROM attempts WHERE id=?", (request["current_attempt_id"],)
                ).fetchone()
            effective_orphan = request["status"] == "orphaned" or (
                request["status"] in EXECUTING and attempt and attempt["lease_expires_at"] <= now
            )
            if not effective_orphan:
                raise CollectiveError(
                    "INVALID_STATE", "only orphaned or expired executing work can recover"
                )
            if action == "reopen" and now >= request["offer_deadline"]:
                raise CollectiveError(
                    "OFFER_WINDOW_CLOSED", "offer deadline passed; cancel and create a replacement"
                )
            if attempt:
                db.execute(
                    "UPDATE attempts SET state='abandoned',finished_at=? WHERE id=?",
                    (now, attempt["id"]),
                )
                self._release_attempt(db, attempt["id"], now)
            if action == "reopen":
                status = "open"
                db.execute(
                    "UPDATE requests SET status='open',control='none',current_attempt_id=NULL,generation=generation+1,revision=revision+1,updated_at=? WHERE id=?",
                    (now, request_id),
                )
            else:
                status = "cancelled"
                db.execute(
                    "UPDATE requests SET status='cancelled',control='none',revision=revision+1,updated_at=? WHERE id=?",
                    (now, request_id),
                )
            message_id = self._message(
                db,
                now=now,
                kind="state",
                body=(
                    f"Operator attested previous execution stopped; recovery action {action}. "
                    f"Reason: {reason}"
                ),
                sender=None,
                thread_id=request["thread_id"],
                source="operator",
                event_key=f"recover:{request_id}:{request['revision'] + 1}",
            )
            return {
                "request_id": request_id,
                "status": status,
                "revision": request["revision"] + 1,
                "message_id": message_id,
            }
