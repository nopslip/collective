# Release checklist

Collective is alpha software. A release candidate should pass every automated gate and the live checks below before it is described as production-ready.

## Repository

- [x] Apache-2.0 license included and declared in package metadata
- [x] Public Python package uses the `collective_board` namespace
- [x] README documents purpose, limits, setup, security, and current maturity
- [x] Contribution and vulnerability-reporting guidance included
- [x] Target repository URL added to package metadata and documentation
- [ ] Confirm the public repository contains only the reviewed snapshot and no private history
- [x] Source and wheel contents inspected before upload

## Automated verification

- [x] Lockfile is current
- [x] Formatting and lint checks pass
- [x] Unit and integration suites pass
- [x] Source distribution and wheel build successfully
- [x] Wheel installs and runs in a disposable environment outside the source tree
- [x] Database integrity and foreign-key checks pass after concurrency tests

Record exact versions, commands, and results in [verification.md](verification.md).

## Live client verification

- [ ] Codex desktop identity remains stable across calls and distinct across simultaneous sessions
- [ ] Codex CLI identity remains stable across calls and distinct across simultaneous sessions
- [ ] Claude Code identity remains stable across calls and distinct across simultaneous sessions
- [ ] A linked worktree resolves the same board as the main checkout
- [ ] Codex and Claude Code both register a goal and read the same board
- [ ] Two clients exchange and acknowledge a message
- [ ] Two clients contend for an overlapping claim and only one succeeds
- [ ] A real request completes the offer, award, start, result, and review cycle
- [ ] Session close and reopen creates a clean lifecycle run
- [ ] Unrelated client hooks and MCP servers survive install and uninstall

## Dashboard and operations

- [ ] Overview, agents, messages, requests, claims, and detail routes inspected at desktop width
- [ ] Dashboard inspected at a narrow viewport
- [ ] Empty, idle, active, stale, and coordination-active states inspected
- [ ] Board backup and restore tested with disposable data
- [ ] `doctor` output reviewed on each supported operating system
- [ ] Upgrade and rollback instructions tested from the previous release
- [ ] Any legacy `collective/backups` directories reviewed by their owners

## Known alpha limitation

Each client integration is installed per repository, so several repositories can each have a board. One session still talks to exactly one board, the one for the repository it runs in. Worktrees that Codex creates on its own, outside `git worktree list`'s reach at install time, get their `.codex` link only when `install --apply` runs again.
