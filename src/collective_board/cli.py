"""Collective command-line interface."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from . import __version__
from .dashboard import serve
from .database import backup, initialize, require_supported_sqlite
from .errors import CollectiveError
from .git_hook import observe_from_environment
from .hooks import main as hook_main
from .installation import apply as apply_install
from .installation import preview as preview_install
from .installation import uninstall as uninstall_client
from .queries import Reader
from .repository import discover, enroll, require_enrolled
from .runner import run_fake
from .service import Service


def _repo(path: str):
    repository = discover(path)
    require_enrolled(repository)
    return repository


def _pinned(common_git_dir: str):
    manifest = Path(common_git_dir).resolve(strict=True) / "collective" / "installation.json"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        root = data["enrolled_root"]
    except (OSError, KeyError, json.JSONDecodeError) as exc:
        raise CollectiveError("REPO_MISMATCH", "pinned repository is not enrolled") from exc
    return discover(root, pinned_common_dir=common_git_dir)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="collective", description="Local coordination control plane for coding agents"
    )
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="explicitly enroll a Git repository")
    init.add_argument("--repo", required=True)

    mcp = commands.add_parser("mcp", help="run the pinned stdio MCP server")
    mcp.add_argument("--vendor", required=True, choices=["claude", "codex"])
    mcp.add_argument("--git-common-dir", required=True)

    hook = commands.add_parser("hook", help="handle one client lifecycle event from stdin")
    hook.add_argument("--vendor", required=True, choices=["claude", "codex"])
    hook.add_argument("--git-common-dir", required=True)

    dashboard = commands.add_parser("dashboard", help="serve a read-only loopback dashboard")
    dashboard.add_argument("--repo", required=True)
    dashboard.add_argument("--port", type=int, default=8767)

    read = commands.add_parser("read", help="print one unbound read-only board view")
    read.add_argument("--repo", required=True)
    read.add_argument("--view", default="overview")
    read.add_argument("--limit", type=int, default=20)

    doctor = commands.add_parser(
        "doctor", help="check local prerequisites without network or models"
    )
    doctor.add_argument("--repo")
    doctor.add_argument("--workers", action="store_true")

    backup_command = commands.add_parser("backup", help="make a consistent SQLite backup")
    backup_command.add_argument("--repo", required=True)
    backup_command.add_argument("--output", required=True)

    git_commit = commands.add_parser("git-post-commit", help="best-effort commit observation")
    git_commit.add_argument("--repo", required=True)
    git_commit.add_argument("--vendor", choices=["claude", "codex"])

    recover_request = commands.add_parser("recover", help="recover confirmed-stopped orphan work")
    recover_request.add_argument("--repo", required=True)
    recover_request.add_argument("--request", required=True, type=int)
    recover_request.add_argument("--action", required=True, choices=["reopen", "cancel"])
    recover_request.add_argument("--previous-stopped", action="store_true", required=True)
    recover_request.add_argument("--reason", required=True)

    worker = commands.add_parser("worker", help="run an explicitly enabled foreground worker")
    worker_commands = worker.add_subparsers(dest="worker_command", required=True)
    worker_run = worker_commands.add_parser("run")
    worker_run.add_argument("--repo", required=True)
    worker_run.add_argument("--backend", choices=["fake", "claude"], default="fake")
    worker_run.add_argument("--slots", type=int, choices=[1, 2], default=1)
    worker_run.add_argument("--once", action="store_true", help=argparse.SUPPRESS)
    worker_run.add_argument("--live", action="store_true")
    worker_run.add_argument("--model")
    worker_run.add_argument("--max-job-usd")
    worker_run.add_argument("--max-run-usd")

    recover = commands.add_parser("recover-runner", help="attest that a previous runner stopped")
    recover.add_argument("--repo", required=True)
    recover.add_argument("--run", required=True)
    recover.add_argument("--previous-stopped", action="store_true", required=True)
    recover.add_argument("--reason", required=True)

    install = commands.add_parser("install", help="preview or apply one client integration")
    install.add_argument("--client", required=True, choices=["claude", "codex"])
    install.add_argument("--repo", required=True)
    install.add_argument("--apply", action="store_true")
    install.add_argument("--config-home", type=Path, help=argparse.SUPPRESS)

    uninstall = commands.add_parser("uninstall", help="remove unchanged owned client entries")
    uninstall.add_argument("--client", required=True, choices=["claude", "codex"])
    uninstall.add_argument("--repo", required=True)
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "init":
            repository = discover(args.repo)
            enroll(repository)
            initialize(repository.database_path)
            print(
                json.dumps(
                    {"repo_id": repository.repo_id, "database": os.fspath(repository.database_path)}
                )
            )
        elif args.command == "mcp":
            from .mcp_server import run as run_mcp

            run_mcp(_pinned(args.git_common_dir), args.vendor)
        elif args.command == "hook":
            return hook_main(args.vendor, args.git_common_dir)
        elif args.command == "dashboard":
            serve(Service(_repo(args.repo)), args.port)
        elif args.command == "read":
            data = Reader(Service(_repo(args.repo))).read(
                token=None, vendor=None, view=args.view, limit=args.limit
            )
            print(json.dumps(data, indent=2, ensure_ascii=False))
        elif args.command == "doctor":
            require_supported_sqlite()
            report = {
                "python": sys.version.split()[0],
                "sqlite": __import__("sqlite3").sqlite_version,
                "git": shutil.which("git"),
                "ok": True,
            }
            if args.repo:
                repository = _repo(args.repo)
                report["repo_id"] = repository.repo_id
                report["database"] = os.fspath(repository.database_path)
            if args.workers:
                report["claude"] = shutil.which("claude")
                report["worker_probe"] = (
                    "help/capability combination requires explicit M0 verification"
                )
            print(json.dumps(report, indent=2))
        elif args.command == "backup":
            repository = _repo(args.repo)
            backup(repository.database_path, Path(args.output).expanduser().resolve())
            print(args.output)
        elif args.command == "git-post-commit":
            repository = _repo(args.repo)
            try:
                result = observe_from_environment(repository, args.repo, args.vendor)
                print(json.dumps(result))
            except Exception as exc:
                print(f"collective commit observation skipped: {exc}", file=sys.stderr)
            return 0
        elif args.command == "recover":
            result = Service(_repo(args.repo)).recover_request(
                args.request,
                action=args.action,
                previous_stopped=args.previous_stopped,
                reason=args.reason,
            )
            print(json.dumps(result))
        elif args.command == "worker":
            repository = _repo(args.repo)
            if args.backend == "claude":
                gates = [
                    args.live,
                    args.model,
                    args.max_job_usd,
                    args.max_run_usd,
                    os.environ.get("ANTHROPIC_API_KEY"),
                ]
                if not all(gates):
                    raise CollectiveError(
                        "INVALID_INPUT",
                        "live Claude requires --live, model, both budgets, and ANTHROPIC_API_KEY",
                    )
                raise CollectiveError(
                    "INVALID_STATE",
                    "live adapter launch remains disabled until the M0 capability probe is explicitly approved",
                )
            print(json.dumps(run_fake(Service(repository), slots=args.slots, once=args.once)))
        elif args.command == "recover-runner":
            result = Service(_repo(args.repo)).stop_runner(args.run, lost=True, reason=args.reason)
            print(json.dumps(result))
        elif args.command == "install":
            repository = _repo(args.repo)
            executable = str(Path(shutil.which("collective") or sys.argv[0]).resolve())
            operation = apply_install if args.apply else preview_install
            result = operation(
                args.client,
                repository,
                executable=executable,
                config_home=args.config_home,
            )
            print(json.dumps(result, indent=2))
        elif args.command == "uninstall":
            result = uninstall_client(args.client, _repo(args.repo))
            print(json.dumps(result, indent=2))
        return 0
    except CollectiveError as exc:
        print(json.dumps({"ok": False, "error": exc.as_dict()}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
