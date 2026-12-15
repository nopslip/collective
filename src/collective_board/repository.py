"""Git repository discovery without relying on inherited server cwd."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .errors import CollectiveError


@dataclass(frozen=True, slots=True)
class Repository:
    worktree: Path
    common_git_dir: Path
    repo_id: str

    @property
    def collective_dir(self) -> Path:
        return self.common_git_dir / "collective"

    @property
    def database_path(self) -> Path:
        return self.collective_dir / "board.sqlite3"

    @property
    def installation_path(self) -> Path:
        return self.collective_dir / "installation.json"


def _git(path: Path, *args: str) -> str:
    try:
        completed = subprocess.run(
            ["git", "-C", os.fspath(path), *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
            shell=False,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise CollectiveError("REPO_MISMATCH", f"not a supported Git worktree: {path}") from exc
    return completed.stdout.strip()


def discover(path: str | Path, *, pinned_common_dir: str | Path | None = None) -> Repository:
    requested = Path(path).expanduser()
    try:
        physical = requested.resolve(strict=True)
    except OSError as exc:
        raise CollectiveError(
            "REPO_MISMATCH",
            f"repository path does not exist or is inaccessible: {requested}",
        ) from exc
    if _git(physical, "rev-parse", "--is-bare-repository") == "true":
        raise CollectiveError("REPO_MISMATCH", "bare repositories are not supported")
    top = Path(_git(physical, "rev-parse", "--show-toplevel")).resolve(strict=True)
    common = Path(
        _git(physical, "rev-parse", "--path-format=absolute", "--git-common-dir")
    ).resolve(strict=True)
    if pinned_common_dir is not None:
        try:
            pinned = Path(pinned_common_dir).resolve(strict=True)
        except OSError as exc:
            raise CollectiveError(
                "REPO_MISMATCH", f"pinned Git directory is inaccessible: {pinned_common_dir}"
            ) from exc
        if common != pinned:
            raise CollectiveError("REPO_MISMATCH", "worktree belongs to another repository")
    repository_id = hashlib.sha256(os.fspath(common).encode("utf-8")).hexdigest()
    return Repository(top, common, repository_id)


def observe_worktree(path: str | Path, expected_common: str | Path) -> dict:
    repo = discover(path, pinned_common_dir=expected_common)
    return {
        "worktree": os.fspath(repo.worktree),
        "branch": _git(repo.worktree, "branch", "--show-current") or None,
        "head_commit": _git(repo.worktree, "rev-parse", "HEAD"),
    }


def enroll(repository: Repository) -> None:
    repository.collective_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(repository.collective_dir, 0o700)
    payload = {
        "schema_version": 1,
        "repo_id": repository.repo_id,
        "common_git_dir": os.fspath(repository.common_git_dir),
        "enrolled_root": os.fspath(repository.worktree),
        "clients": {},
    }
    if repository.installation_path.exists():
        current = require_enrolled(repository)
        payload["clients"] = current.get("clients", {})
    temporary = repository.installation_path.with_suffix(".json.tmp")
    old_umask = os.umask(0o077)
    try:
        temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.chmod(temporary, 0o600)
        temporary.replace(repository.installation_path)
    finally:
        os.umask(old_umask)


def require_enrolled(repository: Repository) -> dict:
    try:
        payload = json.loads(repository.installation_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CollectiveError(
            "REPO_MISMATCH", "repository is not enrolled; run collective init"
        ) from exc
    configured = payload.get("common_git_dir")
    if not configured or payload.get("repo_id") != repository.repo_id:
        raise CollectiveError("REPO_MISMATCH", "enrollment does not match the repository")
    if Path(configured).resolve(strict=True) != repository.common_git_dir:
        raise CollectiveError("REPO_MISMATCH", "enrollment points to another repository")
    return payload
