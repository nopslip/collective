"""Deterministic repository and interactive-session identifiers."""

import hashlib
import json
import secrets

from .errors import invalid


def validate_native_id(value: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 256:
        raise invalid("native session id must contain 1 to 256 characters")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise invalid("native session id cannot contain control characters")
    return value


def repo_id(common_git_dir: str) -> str:
    return hashlib.sha256(common_git_dir.encode("utf-8")).hexdigest()


def session_id(repository_id: str, vendor: str, native_id: str) -> str:
    validate_native_id(native_id)
    if vendor not in {"claude", "codex"}:
        raise invalid("interactive vendor must be claude or codex")
    raw = json.dumps([repository_id, vendor, native_id], separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def new_context_token() -> str:
    return secrets.token_urlsafe(32)
