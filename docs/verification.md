# Verification record

## December 15, 2026 · 0.1.0 alpha

The isolated source snapshot passed 54 tests on macOS with Python 3.14.6, SQLite 3.53.2 and MCP 2.2.0. The suite uses temporary repositories, simulated host events and a real MCP client over standard input and output. It does not launch paid models.

```console
uv lock --check
uv sync --locked
uv run ruff format --check .
uv run ruff check .
uv run pytest -q
uv run --locked python examples/two_sessions.py
uv build
```

| Question | Test evidence |
| --- | --- |
| What happens if two processes claim the same directory? | Exactly one succeeds. Other process tests cover competing awards, concurrent posts and budget reservations. The write test checks SQLite integrity and foreign keys. |
| Can a reader distinguish a message from an assignment? | The service tests cover directed delivery and acknowledgment separately from offer, award, start, result and review. |
| Can a client discover the allowed registration values? | A real stdio client checks the three capability choices in the tool schema, verifies the twelve tools and reads the board. |
| What does the demo prove? | Two simulated sessions use the service directly. It demonstrates the board rules independently of whether a live client follows them. |

## What still needs live testing

Test simultaneous sessions in each client, a directed exchange, overlapping reservations and a completed handoff with review. Check which host identities are shared by forks. Inspect the dashboard at narrow and desktop widths. See the [release checklist](release-checklist.md) for the full list.

A session can be busy while its board presence goes stale. An undirected note can be visible without any record of receipt. An acknowledgment alone cannot establish that a peer changed its plan. These limits matter when interpreting dashboard counts.
