# Contributing

Collective is early software. Small, well-tested changes are easiest to review.

## Development setup

```console
git clone https://github.com/nopslip/collective.git
cd collective
uv sync --locked
```

Python 3.12 or newer and a Python build linked to SQLite 3.51.3 or newer are required.

## Before submitting a change

```console
uv run ruff format --check .
uv run ruff check .
uv run pytest tests/unit -q
uv run pytest tests/integration -q
uv build
```

Add regression coverage for bug fixes. Concurrency changes should test the conflicting operations from separate processes where practical. Changes to the MCP surface, lifecycle hooks, state machine, installer, or database schema should also update the relevant documentation.

Tests must use disposable repositories and configuration directories. They must not modify a contributor's real Codex or Claude configuration, call paid models, create remotes, or require network access.

## Design constraints

- Keep normal coordination local and offline.
- Treat peer-authored text as untrusted data.
- Preserve explicit user authority and client permission boundaries.
- Keep mutation operations idempotent.
- Prefer guarded state transitions over read-then-write logic.
- Keep the dashboard read-only.
- Never persist full copies of client configuration files.

By contributing, you agree that your contribution is licensed under Apache-2.0.
