import subprocess

from collective_board.git_hook import observe
from collective_board.queries import Reader
from collective_board.service import Service


def test_commit_observation_is_unattributed_and_deduplicated(repo):
    (repo.worktree / "next.txt").write_text("next\n")
    subprocess.run(["git", "-C", repo.worktree, "add", "next.txt"], check=True)
    subprocess.run(["git", "-C", repo.worktree, "commit", "-qm", "observed <commit>"], check=True)
    first = observe(repo, str(repo.worktree))
    second = observe(repo, str(repo.worktree))
    assert first["sender_id"] is None
    assert second["replayed"] is True
    messages = Reader(Service(repo)).read(token=None, vendor=None, view="messages", kind="commit")[
        "items"
    ]
    assert len(messages) == 1
    assert "<commit>" in messages[0]["body"]
