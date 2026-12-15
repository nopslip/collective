from __future__ import annotations

import subprocess

import pytest

from collective_board.database import initialize
from collective_board.repository import discover, enroll
from collective_board.service import Service


class Clock:
    def __init__(self, now: int = 1_800_000_000):
        self.value = now

    def __call__(self) -> int:
        return self.value

    def advance(self, seconds: int) -> None:
        self.value += seconds


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo with spaces"
    subprocess.run(["git", "init", "-q", root], check=True)
    subprocess.run(["git", "-C", root, "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", root, "config", "user.name", "Test"], check=True)
    (root / "seed.txt").write_text("seed\n")
    subprocess.run(["git", "-C", root, "add", "seed.txt"], check=True)
    subprocess.run(["git", "-C", root, "commit", "-qm", "seed"], check=True)
    repository = discover(root)
    enroll(repository)
    initialize(repository.database_path)
    return repository


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def service(repo, clock):
    return Service(repo, clock=clock)


def actor(service, repo, native_id, *, goal="Test goal", capabilities=(), accepting=False):
    session = service.ensure_interactive("codex", native_id, str(repo.worktree))
    service.register(
        session["context_token"],
        "codex",
        goal=goal,
        capabilities=list(capabilities),
        accepting_work=accepting,
        operation_id=f"register-{native_id}",
    )
    return session
