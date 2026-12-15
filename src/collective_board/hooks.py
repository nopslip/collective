"""Deterministic stdin/stdout client hook adapter."""

from __future__ import annotations

import json
import sys
from typing import Any

from .constants import MAX_INJECTION_BYTES, TOOL_NAMES, rules_for
from .database import initialize
from .errors import CollectiveError
from .queries import Reader
from .repository import discover, require_enrolled
from .service import Service


def _tool_names() -> set[str]:
    return {f"mcp__collective__{name}" for name in TOOL_NAMES}


def _context(reader: Reader, token: str, vendor: str) -> str:
    board = reader.read(token=token, vendor=vendor, view="overview", limit=10)
    payload = json.dumps(board, ensure_ascii=False, separators=(",", ":"))
    prefix = rules_for(vendor) + "\nCurrent board snapshot:\n"
    encoded = (prefix + payload).encode("utf-8")
    if len(encoded) <= MAX_INJECTION_BYTES:
        return encoded.decode()
    return encoded[: MAX_INJECTION_BYTES - 3].decode("utf-8", "ignore") + "..."


def handle(payload: dict[str, Any], *, vendor: str, pinned_common_dir: str) -> dict | None:
    native_id = payload.get("session_id")
    cwd = payload.get("cwd")
    event = payload.get("hook_event_name")
    repository = discover(cwd, pinned_common_dir=pinned_common_dir)
    require_enrolled(repository)
    initialize(repository.database_path)
    service = Service(repository)
    if event == "SessionStart":
        session = service.ensure_interactive(vendor, native_id, cwd)
        context = _context(Reader(service), session["context_token"], vendor)
        return {
            "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}
        }
    if event == "PreToolUse" and payload.get("tool_name") in _tool_names():
        token = service.resolve_token(vendor, native_id)
        original = payload.get("tool_input")
        if not isinstance(original, dict):
            raise CollectiveError("INVALID_INPUT", "Collective tool input must be an object")
        updated = dict(original)
        updated["context_token"] = token
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "updatedInput": updated,
            }
        }
    if event == "SessionEnd":
        token = service.resolve_token(vendor, native_id)
        actor = service.ensure_interactive(vendor, native_id, cwd)
        service.close(
            token,
            vendor,
            summary="Session ended by the host.",
            operation_id=f"session-end-{actor['session_id']}-{actor['run_number']}",
            forced_session_end=True,
        )
    return None


def main(vendor: str, pinned_common_dir: str) -> int:
    try:
        payload = json.load(sys.stdin)
        result = handle(payload, vendor=vendor, pinned_common_dir=pinned_common_dir)
        if result is not None:
            json.dump(result, sys.stdout, separators=(",", ":"))
            sys.stdout.write("\n")
        return 0
    except Exception as exc:
        tool_name = payload.get("tool_name") if isinstance(locals().get("payload"), dict) else None
        if tool_name in _tool_names():
            result = {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": f"Collective identity injection failed: {exc}",
                }
            }
            json.dump(result, sys.stdout, separators=(",", ":"))
            sys.stdout.write("\n")
            return 0
        print(f"collective hook degraded: {exc}", file=sys.stderr)
        return 0
