"""Show what a board note, a directed message and a claim actually do."""

import os
import subprocess
import tempfile
from pathlib import Path

from collective_board.database import initialize
from collective_board.queries import Reader
from collective_board.repository import discover, enroll
from collective_board.service import Service


def demo(root: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True)

    git("init", "-q")
    git(
        "-c",
        "user.name=Demo",
        "-c",
        "user.email=demo@example.org",
        "commit",
        "-qm",
        "Empty demo",
        "--allow-empty",
    )
    repo = discover(root)
    enroll(repo)
    initialize(repo.database_path)
    board = Service(repo)

    def session(vendor: str, goal: str) -> dict:
        actor = board.ensure_interactive(vendor, f"demo-{vendor}", str(repo.worktree))
        board.register(
            actor["context_token"],
            vendor,
            goal=goal,
            capabilities=["code"],
            accepting_work=False,
            operation_id=f"register-{vendor}",
        )
        return actor

    api = session("claude", "Update the API response")
    client = session("codex", "Update the API client")
    author = api["context_token"]
    reader = client["context_token"]
    note = board.post(
        author,
        "claude",
        operation_id="note",
        kind="note",
        body="The response field is changing from name to display_name.",
    )
    print(f"Shared note stored. Direct recipients: {note['recipient_count']}")

    target = [{"scope": "file", "target": "schema.json"}]

    def reserve(token: str, vendor: str, op: str) -> bool:
        result = board.claim(token, vendor, requested=target, operation_id=op)
        print(f"{vendor} requests schema.json: {'granted' if result['granted'] else 'denied'}")
        return result["granted"]

    first = reserve(author, "claude", "claim-api")
    second = reserve(reader, "codex", "claim-client")
    message = board.post(
        author,
        "claude",
        operation_id="direct",
        kind="fyi",
        body="I have schema.json. Please check the client mapping.",
        to=[client["session_id"]],
        ack_required=True,
    )
    inbox = Reader(board).read(token=reader, vendor="codex", view="inbox")
    print(f"Directed messages in the codex inbox: {len(inbox['items'])}")
    board.acknowledge(reader, "codex", [message["message_id"]], "receipt")
    print("codex acknowledges receipt. No task has been assigned.")
    board.release(author, "claude", requested=target, operation_id="release-api")
    print("claude releases schema.json.")
    retry = reserve(reader, "codex", "retry-client")
    if (note["recipient_count"], first, second, len(inbox["items"]), retry) != (
        0,
        True,
        False,
        1,
        True,
    ):
        raise RuntimeError("Unexpected demo result")


if __name__ == "__main__":
    # Do not inherit a caller's repository or personal Git hooks.
    for key in list(os.environ):
        if key.startswith("GIT_"):
            del os.environ[key]
    os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    with tempfile.TemporaryDirectory() as directory:
        demo(Path(directory))
