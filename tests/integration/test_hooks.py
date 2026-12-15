from collective_board.hooks import handle
from collective_board.queries import Reader
from collective_board.service import Service


def test_hook_creates_identity_and_overwrites_stale_token(repo):
    common = str(repo.common_git_dir)
    start = handle(
        {
            "session_id": "native-1",
            "cwd": str(repo.worktree),
            "hook_event_name": "SessionStart",
        },
        vendor="codex",
        pinned_common_dir=common,
    )
    context = start["hookSpecificOutput"]["additionalContext"]
    assert "local coordination control plane" in context
    assert "call board_register" in context
    assert "Current board snapshot" in context
    rewritten = handle(
        {
            "session_id": "native-1",
            "cwd": str(repo.worktree),
            "hook_event_name": "PreToolUse",
            "tool_name": "mcp__collective__board_post",
            "tool_input": {"body": "hello", "context_token": "stale"},
        },
        vendor="codex",
        pinned_common_dir=common,
    )
    updated = rewritten["hookSpecificOutput"]["updatedInput"]
    assert updated["body"] == "hello"
    assert updated["context_token"] != "stale"
    unrelated = handle(
        {
            "session_id": "native-1",
            "cwd": str(repo.worktree),
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "true"},
        },
        vendor="codex",
        pinned_common_dir=common,
    )
    assert unrelated is None


def test_session_end_closes_each_reopened_run(repo):
    common = str(repo.common_git_dir)
    start = {
        "session_id": "native-reused",
        "cwd": str(repo.worktree),
        "hook_event_name": "SessionStart",
    }
    end = start | {"hook_event_name": "SessionEnd"}
    service = Service(repo)

    for run_number in (1, 2):
        handle(start, vendor="codex", pinned_common_dir=common)
        token = service.resolve_token("codex", "native-reused")
        service.register(
            token,
            "codex",
            goal=f"Run {run_number}",
            capabilities=[],
            accepting_work=False,
            operation_id=f"register-run-{run_number}",
        )
        handle(end, vendor="codex", pinned_common_dir=common)
        session = Reader(service).read(
            token=None,
            vendor=None,
            view="sessions",
            session_id=service.ensure_interactive("codex", "native-reused", str(repo.worktree))[
                "session_id"
            ],
        )["session"]
        assert session["status"] == "closed"
        assert session["run_number"] == run_number


def test_session_start_context_tells_claude_how_to_reach_deferred_tools(repo):
    common = str(repo.common_git_dir)
    claude = handle(
        {
            "session_id": "native-claude",
            "cwd": str(repo.worktree),
            "hook_event_name": "SessionStart",
        },
        vendor="claude",
        pinned_common_dir=common,
    )["hookSpecificOutput"]["additionalContext"]
    codex = handle(
        {
            "session_id": "native-codex",
            "cwd": str(repo.worktree),
            "hook_event_name": "SessionStart",
        },
        vendor="codex",
        pinned_common_dir=common,
    )["hookSpecificOutput"]["additionalContext"]
    # Claude Code defers MCP tool schemas behind ToolSearch; the context must say so and
    # must put the register/claim rule before anything else the host appends after it.
    assert claude.startswith("Collective")
    assert "ToolSearch" in claude
    assert "select:mcp__collective__board_register" in claude
    assert "before your first edit" in claude
    assert "ToolSearch" not in codex
