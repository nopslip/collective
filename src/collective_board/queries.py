"""Bounded public board reads and dashboard snapshots."""

from __future__ import annotations

import base64
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .constants import MAX_RESPONSE_BYTES, SESSION_STALE_S
from .database import connect_read
from .errors import CollectiveError, invalid
from .service import Service
from .validation import normalize_resource, overlaps


def _signature(view: str, filters: dict[str, Any]) -> str:
    active = {
        key: value for key, value in filters.items() if value is not None and value is not False
    }
    order = "asc" if view in {"inbox", "thread", "sessions"} else "desc"
    return json.dumps(
        {"view": view, "filters": active, "order": order},
        separators=(",", ":"),
        sort_keys=True,
    )


def _cursor(value: str | None, view: str, signature: str) -> int | None:
    if value is None:
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
    except Exception as exc:
        raise invalid("cursor is malformed") from exc
    if (
        payload.get("view") != view
        or payload.get("signature") != signature
        or not isinstance(payload.get("id"), int)
    ):
        raise invalid("cursor does not match this view")
    return payload["id"]


def _next(view: str, item_id: int, signature: str) -> str:
    raw = json.dumps(
        {"view": view, "id": item_id, "signature": signature}, separators=(",", ":")
    ).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _public_session(row: sqlite3.Row, now: int) -> dict:
    data = dict(row)
    data.pop("context_token", None)
    data.pop("native_id", None)
    data["capabilities"] = json.loads(data.pop("capabilities_json"))
    data["computed_status"] = (
        "closed"
        if data["status"] == "closed"
        else "stale"
        if now - data["last_heartbeat"] >= SESSION_STALE_S
        else "active"
    )
    data["goal_pending"] = not bool(data["goal"])
    data["board_idle_seconds"] = max(0, now - data["last_heartbeat"])
    data["elapsed_seconds"] = max(0, (data["closed_at"] or now) - data["started_at"])
    return data


def _annotate_worktrees(value: Any) -> None:
    if isinstance(value, dict):
        if "worktree" in value and "computed_status" in value:
            value["worktree_missing"] = not Path(value["worktree"]).exists()
        for child in value.values():
            _annotate_worktrees(child)
    elif isinstance(value, list):
        for child in value:
            _annotate_worktrees(child)


def _message(row: sqlite3.Row) -> dict:
    keys = set(row.keys())
    return {
        key: row[key]
        for key in (
            "id",
            "thread_id",
            "sender_id",
            "kind",
            "body",
            "ref",
            "reply_to",
            "source",
            "created_at",
        )
        if key in keys
    }


def _claim_effective(db: sqlite3.Connection, row: sqlite3.Row, now: int) -> bool:
    effective = row["released_at"] is None and row["expires_at"] > now
    if effective and row["attempt_id"] is not None:
        attempt = db.execute(
            "SELECT a.state,a.lease_expires_at,r.current_attempt_id "
            "FROM attempts a JOIN requests r ON r.id=a.request_id WHERE a.id=?",
            (row["attempt_id"],),
        ).fetchone()
        effective = bool(
            attempt
            and attempt["state"] in {"assigned", "running"}
            and attempt["lease_expires_at"] > now
            and attempt["current_attempt_id"] == row["attempt_id"]
        )
    return effective


class Reader:
    def __init__(self, service: Service):
        self.service = service

    @contextmanager
    def _connection(self, token: str | None, vendor: str | None):
        if token:
            with self.service._transaction() as db:
                actor = self.service._session(db, token, vendor)
                now = self.service.now()
                self.service._touch(db, actor["id"], now)
                yield db, actor, now
        else:
            with connect_read(self.service.path) as db:
                yield db, None, self.service.now()

    def read(
        self,
        *,
        token: str | None,
        vendor: str | None,
        view: str,
        limit: int = 20,
        cursor: str | None = None,
        **filters: Any,
    ) -> dict:
        if view not in {
            "overview",
            "inbox",
            "thread",
            "requests",
            "request",
            "claims",
            "sessions",
            "messages",
        }:
            raise invalid("unknown board view")
        if not isinstance(limit, int) or not 1 <= limit <= 50:
            raise invalid("limit must be between 1 and 50")
        allowed = {
            "overview": {"include_closed"},
            "inbox": {"include_delivered"},
            "thread": {"thread_id"},
            "requests": {
                "status",
                "capability",
                "requester_id",
                "worker_id",
                "eligible_only",
                "include_closed",
            },
            "request": {"request_id"},
            "claims": {"scope", "target", "owner_id", "include_released"},
            "sessions": {"session_id", "include_closed"},
            "messages": {"message_id", "kind", "sender_id"},
        }[view]
        active = {
            name for name, value in filters.items() if value is not None and value is not False
        }
        unexpected = active - allowed
        if unexpected:
            raise invalid(f"fields do not belong to {view} view: {sorted(unexpected)}")
        signature = _signature(view, {name: filters.get(name) for name in sorted(allowed)})
        position = _cursor(cursor, view, signature)
        with self._connection(token, vendor) as (db, actor, now):
            if view == "overview":
                result = self._overview(
                    db, actor, now, limit, bool(filters.get("include_closed", False))
                )
            elif view == "inbox":
                if actor is None:
                    raise CollectiveError("IDENTITY_UNAVAILABLE", "inbox requires bound identity")
                result = self._inbox(
                    db,
                    actor,
                    now,
                    limit,
                    position,
                    bool(filters.get("include_delivered", False)),
                    signature,
                )
            elif view == "thread":
                result = self._thread(
                    db, actor, now, limit, position, filters.get("thread_id"), signature
                )
            elif view in {"requests", "request"}:
                result = self._requests(
                    db,
                    actor,
                    now,
                    limit,
                    position,
                    single=filters.get("request_id") if view == "request" else None,
                    filters=filters,
                    signature=signature,
                )
            elif view == "claims":
                result = self._claims(db, now, limit, position, filters, signature)
            elif view == "sessions":
                result = self._sessions(
                    db,
                    now,
                    limit,
                    position,
                    filters.get("session_id"),
                    bool(filters.get("include_closed", False)),
                    signature,
                )
            else:
                result = self._messages(db, actor, now, limit, position, filters, signature)
            result["view"] = view
            result["now"] = now
            result["self"] = {"id": actor["id"], "vendor": actor["vendor"]} if actor else None
        _annotate_worktrees(result)
        encoded = json.dumps(result, separators=(",", ":"), ensure_ascii=False).encode()
        if len(encoded) > MAX_RESPONSE_BYTES:
            raise CollectiveError(
                "INVALID_INPUT", "requested page exceeds response budget; use a smaller limit"
            )
        return result

    def _overview(self, db, actor, now, limit, include_closed):
        session_where = "" if include_closed else " WHERE status='active'"
        session_rows = db.execute(
            "SELECT * FROM sessions" + session_where + " ORDER BY id LIMIT ?", (limit + 1,)
        ).fetchall()
        sessions = [_public_session(row, now) for row in session_rows[:limit]]
        request_rows = db.execute(
            "SELECT * FROM requests WHERE status='open' ORDER BY id DESC LIMIT ?", (limit + 1,)
        ).fetchall()
        requests = [self._request_summary(db, row, now) for row in request_rows[:limit]]
        message_rows = db.execute(
            "SELECT * FROM messages ORDER BY id DESC LIMIT ?", (limit + 1,)
        ).fetchall()
        messages = []
        for row in message_rows[:limit]:
            item = _message(row)
            if len(item["body"]) > 600:
                item["body"] = item["body"][:599] + "…"
                item["preview"] = True
            messages.append(item)
        controls = []
        assignments = []
        if actor:
            controls = [
                dict(row)
                for row in db.execute(
                    "SELECT id,status,control,revision,current_attempt_id FROM requests WHERE control<>'none' AND current_attempt_id IN (SELECT id FROM attempts WHERE worker_id=?)",
                    (actor["id"],),
                )
            ]
            assignments = [
                dict(row)
                for row in db.execute(
                    "SELECT a.id,a.request_id,a.state,a.generation,a.lease_expires_at FROM attempts a WHERE a.worker_id=? AND a.state IN ('assigned','running')",
                    (actor["id"],),
                )
            ]
        claim_rows = db.execute(
            "SELECT * FROM claims WHERE released_at IS NULL AND expires_at>?", (now,)
        ).fetchall()
        active_claim_count = sum(_claim_effective(db, row, now) for row in claim_rows)
        session_signature = _signature("sessions", {"include_closed": include_closed})
        request_signature = _signature("requests", {"status": "open"})
        message_signature = _signature("messages", {})
        return {
            "sessions": sessions,
            "requests": requests,
            "messages": messages,
            "pending_controls": controls,
            "own_assignments": assignments,
            "counts": {
                "sessions": db.execute("SELECT count(*) FROM sessions" + session_where).fetchone()[
                    0
                ],
                "registered_sessions": db.execute(
                    "SELECT count(*) FROM sessions"
                    + session_where
                    + (" AND goal IS NOT NULL" if session_where else " WHERE goal IS NOT NULL")
                ).fetchone()[0],
                "open_requests": db.execute(
                    "SELECT count(*) FROM requests WHERE status='open'"
                ).fetchone()[0],
                "active_claims": active_claim_count,
                "messages": db.execute("SELECT count(*) FROM messages").fetchone()[0],
                "coordination_messages": db.execute(
                    "SELECT count(*) FROM messages WHERE kind NOT IN ('lifecycle','summary')"
                ).fetchone()[0],
                "recent_coordination_messages": db.execute(
                    "SELECT count(*) FROM messages WHERE kind NOT IN ('lifecycle','summary') "
                    "AND created_at>?",
                    (now - SESSION_STALE_S,),
                ).fetchone()[0],
                "fresh_sessions": db.execute(
                    "SELECT count(*) FROM sessions WHERE status='active' AND last_heartbeat>?",
                    (now - SESSION_STALE_S,),
                ).fetchone()[0],
                "pending_controls": len(controls),
                "own_assignments": len(assignments),
            },
            "continuations": {
                "sessions": (
                    {
                        "view": "sessions",
                        "include_closed": include_closed,
                        "cursor": _next("sessions", sessions[-1]["id"], session_signature),
                    }
                    if len(session_rows) > limit
                    else None
                ),
                "requests": (
                    {
                        "view": "requests",
                        "status": "open",
                        "cursor": _next("requests", requests[-1]["id"], request_signature),
                    }
                    if len(request_rows) > limit
                    else None
                ),
                "messages": (
                    {
                        "view": "messages",
                        "cursor": _next("messages", messages[-1]["id"], message_signature),
                    }
                    if len(message_rows) > limit
                    else None
                ),
            },
        }

    def _inbox(self, db, actor, now, limit, position, include_delivered, signature):
        base_clauses = ["d.recipient_id=?"]
        base_params: list[Any] = [actor["id"]]
        if not include_delivered:
            base_clauses.append(
                "(d.delivered_at IS NULL OR (d.ack_required=1 AND d.acknowledged_at IS NULL))"
            )
        total = db.execute(
            "SELECT count(*) FROM deliveries d JOIN messages m ON m.id=d.message_id WHERE "
            + " AND ".join(base_clauses),
            base_params,
        ).fetchone()[0]
        clauses, params = list(base_clauses), list(base_params)
        if position is not None:
            clauses.append("m.id>?")
            params.append(position)
        rows = db.execute(
            "SELECT m.*,d.delivered_at,d.acknowledged_at,d.ack_required FROM deliveries d JOIN messages m ON m.id=d.message_id WHERE "
            + " AND ".join(clauses)
            + " ORDER BY m.id ASC LIMIT ?",
            (*params, limit + 1),
        ).fetchall()
        items = []
        for row in rows[:limit]:
            item = _message(row)
            item["delivery"] = {
                "delivered_at": row["delivered_at"],
                "acknowledged_at": row["acknowledged_at"],
                "ack_required": bool(row["ack_required"]),
            }
            items.append(item)
        if items:
            db.executemany(
                "UPDATE deliveries SET delivered_at=coalesce(delivered_at,?) WHERE recipient_id=? AND message_id=?",
                [(now, actor["id"], item["id"]) for item in items],
            )
        return {
            "items": items,
            "count": total,
            "next_cursor": _next("inbox", items[-1]["id"], signature)
            if len(rows) > limit
            else None,
        }

    def _thread(self, db, actor, now, limit, position, thread_id, signature):
        thread = db.execute("SELECT * FROM threads WHERE id=?", (thread_id,)).fetchone()
        if thread is None:
            raise CollectiveError("NOT_FOUND", "thread does not exist")
        total = db.execute(
            "SELECT count(*) FROM messages WHERE thread_id=?", (thread_id,)
        ).fetchone()[0]
        clauses, params = ["m.thread_id=?"], [thread_id]
        if position is not None:
            clauses.append("m.id>?")
            params.append(position)
        rows = db.execute(
            "SELECT m.*,d.delivered_at,d.acknowledged_at,d.ack_required FROM messages m LEFT JOIN deliveries d ON d.message_id=m.id AND d.recipient_id=? WHERE "
            + " AND ".join(clauses)
            + " ORDER BY m.id ASC LIMIT ?",
            ((actor["id"] if actor else ""), *params, limit + 1),
        ).fetchall()
        items = [
            _message(row)
            | (
                {
                    "delivery": {
                        "delivered_at": row["delivered_at"],
                        "acknowledged_at": row["acknowledged_at"],
                        "ack_required": bool(row["ack_required"]),
                    }
                }
                if actor and row["ack_required"] is not None
                else {}
            )
            for row in rows[:limit]
        ]
        if actor and items:
            db.executemany(
                "UPDATE deliveries SET delivered_at=coalesce(delivered_at,?) WHERE recipient_id=? AND message_id=?",
                [(now, actor["id"], item["id"]) for item in items],
            )
        request_ids = [
            row[0]
            for row in db.execute(
                "SELECT id FROM requests WHERE thread_id=? ORDER BY id", (thread_id,)
            )
        ]
        return {
            "thread": dict(thread),
            "request_ids": request_ids,
            "items": items,
            "count": total,
            "next_cursor": _next("thread", items[-1]["id"], signature)
            if len(rows) > limit
            else None,
        }

    def _request_summary(self, db, row, now):
        item = dict(row)
        item["scope"] = json.loads(item.pop("scope_json"))
        item["offer_window_closed"] = now >= item["offer_deadline"]
        attempt = None
        if item["current_attempt_id"]:
            attempt = db.execute(
                "SELECT * FROM attempts WHERE id=?", (item["current_attempt_id"],)
            ).fetchone()
        item["stored_status"] = item["status"]
        if (
            attempt
            and item["status"] in {"assigned", "running"}
            and attempt["lease_expires_at"] <= now
        ):
            item["status"] = "orphaned"
        item["current_attempt"] = dict(attempt) if attempt else None
        item["open_offer_count"] = db.execute(
            "SELECT count(*) FROM offers WHERE request_id=? AND status='offered'", (item["id"],)
        ).fetchone()[0]
        return item

    def _requests(self, db, actor, now, limit, position, single, filters, signature):
        if single is not None:
            row = db.execute("SELECT * FROM requests WHERE id=?", (single,)).fetchone()
            if row is None:
                raise CollectiveError("NOT_FOUND", "request does not exist")
            item = self._request_summary(db, row, now)
            item["offers"] = [
                dict(offer)
                for offer in db.execute(
                    "SELECT * FROM offers WHERE request_id=? ORDER BY id", (single,)
                )
            ]
            item["attempts"] = [
                dict(attempt)
                for attempt in db.execute(
                    "SELECT * FROM attempts WHERE request_id=? ORDER BY generation", (single,)
                )
            ]
            return {"request": item}
        clauses, params = [], []
        if not filters.get("include_closed", False):
            clauses.append("r.status NOT IN ('succeeded','rejected','cancelled','failed')")
        for name in ("status", "capability", "requester_id"):
            if filters.get(name) is not None:
                clauses.append(f"r.{name}=?")
                params.append(filters[name])
        if filters.get("worker_id") is not None:
            clauses.append("r.current_attempt_id IN (SELECT id FROM attempts WHERE worker_id=?)")
            params.append(filters["worker_id"])
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = db.execute(
            "SELECT r.* FROM requests r" + where + " ORDER BY r.id DESC",
            params,
        ).fetchall()
        items = [self._request_summary(db, row, now) for row in rows]
        if filters.get("eligible_only"):
            if actor is None:
                raise CollectiveError(
                    "IDENTITY_UNAVAILABLE", "eligible_only requires bound identity"
                )
            capabilities = set(json.loads(actor["capabilities_json"]))
            busy = db.execute(
                "SELECT 1 FROM attempts WHERE worker_id=? AND state IN ('assigned','running')",
                (actor["id"],),
            ).fetchone()
            items = [
                item
                for item in items
                if item["status"] == "open"
                and not item["offer_window_closed"]
                and item["requester_id"] != actor["id"]
                and actor["accepting_work"]
                and item["capability"] in capabilities
                and not busy
            ]
        total = len(items)
        if position is not None:
            items = [item for item in items if item["id"] < position]
        page = items[:limit]
        return {
            "items": page,
            "count": total,
            "next_cursor": _next("requests", page[-1]["id"], signature)
            if len(items) > limit
            else None,
        }

    def _claims(self, db, now, limit, position, filters, signature):
        clauses, params = [], []
        if not filters.get("include_released", False):
            clauses.append("released_at IS NULL")
        if filters.get("owner_id"):
            clauses.append("owner_id=?")
            params.append(filters["owner_id"])
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = db.execute("SELECT * FROM claims" + where + " ORDER BY id DESC", params).fetchall()
        query_scope, query_target = filters.get("scope"), filters.get("target")
        if (query_scope is None) != (query_target is None):
            raise invalid("claims scope and target must be supplied together")
        if query_scope is not None:
            query_scope, query_target = normalize_resource(
                {"scope": query_scope, "target": query_target}
            )
            rows = [
                row
                for row in rows
                if overlaps(row["scope"], row["target"], query_scope, query_target)
            ]
        total = len(rows)
        if position is not None:
            rows = [row for row in rows if row["id"] < position]
        items = []
        for row in rows[:limit]:
            items.append(dict(row) | {"effective": _claim_effective(db, row, now)})
        return {
            "items": items,
            "count": total,
            "next_cursor": _next("claims", items[-1]["id"], signature)
            if len(rows) > limit
            else None,
        }

    def _sessions(self, db, now, limit, position, session_id, include_closed, signature):
        if session_id:
            row = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row is None:
                raise CollectiveError("NOT_FOUND", "session does not exist")
            return {"session": _public_session(row, now)}
        clauses, params = [], []
        if not include_closed:
            clauses.append("status='active'")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        total = db.execute("SELECT count(*) FROM sessions" + where, params).fetchone()[0]
        if position is not None:
            clauses.append("id>?")
            params.append(position)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = db.execute(
            "SELECT * FROM sessions" + where + " ORDER BY id LIMIT ?", (*params, limit + 1)
        ).fetchall()
        items = [_public_session(row, now) for row in rows[:limit]]
        return {
            "items": items,
            "count": total,
            "next_cursor": _next("sessions", items[-1]["id"], signature)
            if len(rows) > limit
            else None,
        }

    def _messages(self, db, actor, now, limit, position, filters, signature):
        message_id = filters.get("message_id")
        if message_id is not None:
            if position is not None or filters.get("kind") or filters.get("sender_id"):
                raise invalid("single message lookup cannot combine filters or cursor")
            row = db.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
            if row is None:
                raise CollectiveError("NOT_FOUND", "message does not exist")
            if actor:
                db.execute(
                    "UPDATE deliveries SET delivered_at=coalesce(delivered_at,?) WHERE recipient_id=? AND message_id=?",
                    (now, actor["id"], message_id),
                )
            return {"message": _message(row)}
        clauses, params = [], []
        for name, column in (("kind", "kind"), ("sender_id", "sender_id")):
            if filters.get(name) is not None:
                clauses.append(f"{column}=?")
                params.append(filters[name])
        base_where = " WHERE " + " AND ".join(clauses) if clauses else ""
        total = db.execute("SELECT count(*) FROM messages" + base_where, params).fetchone()[0]
        if position is not None:
            clauses.append("id<?")
            params.append(position)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = db.execute(
            "SELECT * FROM messages" + where + " ORDER BY id DESC LIMIT ?", (*params, limit + 1)
        ).fetchall()
        items = [_message(row) for row in rows[:limit]]
        return {
            "items": items,
            "count": total,
            "next_cursor": _next("messages", items[-1]["id"], signature)
            if len(rows) > limit
            else None,
        }
