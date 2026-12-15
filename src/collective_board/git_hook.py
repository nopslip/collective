"""Best-effort post-commit observation."""

from __future__ import annotations

import os
import subprocess

from .repository import Repository, discover
from .service import Service


def _git(worktree: str, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", worktree, *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=1,
    ).stdout.strip()


def observe(
    repository: Repository,
    worktree: str,
    *,
    vendor: str | None = None,
    native_id: str | None = None,
) -> dict:
    discovered = discover(worktree, pinned_common_dir=repository.common_git_dir)
    root = str(discovered.worktree)
    full_hash = _git(root, "rev-parse", "HEAD")
    subject = _git(root, "show", "-s", "--format=%s", "HEAD")[:500]
    ref = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if ref == "HEAD":
        ref = "detached"
    return Service(repository).record_commit(
        full_hash=full_hash,
        subject=subject,
        worktree=root,
        ref=ref,
        vendor=vendor,
        native_id=native_id,
    )


def observe_from_environment(repository: Repository, worktree: str, vendor: str | None) -> dict:
    native_id = None
    if vendor == "codex":
        native_id = os.environ.get("CODEX_SESSION_ID")
    elif vendor == "claude":
        native_id = os.environ.get("CLAUDE_SESSION_ID")
    return observe(
        repository,
        worktree,
        vendor=vendor if native_id else None,
        native_id=native_id,
    )
