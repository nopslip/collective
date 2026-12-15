"""Previewable, reversible client configuration ownership.

Every integration is written for ONE repository, never for the whole machine. The board is
pinned to a single Git common directory, so a client that loads it in some other project can
only fail there: it is told to register, and identity injection refuses it.

- Codex reads `<main checkout>/.codex/config.toml`. A linked worktree is its own folder, so each
  one gets a `.codex` link back to the main checkout.
- Claude Code gets the server in its per-project ("local") scope inside `~/.claude.json` and the
  hooks in `<main checkout>/.claude/settings.local.json`. It resolves a linked worktree to the
  main checkout for both, so worktrees need nothing.

The entries hold paths from this machine, so they are kept out of Git through `info/exclude`.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from .constants import TOOL_NAMES
from .errors import CollectiveError, invalid
from .repository import Repository, require_enrolled


def _atomic_text(path: Path, content: str) -> None:
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".collective.tmp")
    temporary.write_text(content, encoding="utf-8")
    os.chmod(temporary, mode)
    temporary.replace(path)


def _snapshot(paths: list[Path]) -> dict[Path, tuple[bytes | None, int | None]]:
    return {
        path: (
            path.read_bytes() if path.exists() else None,
            (path.stat().st_mode & 0o777) if path.exists() else None,
        )
        for path in paths
    }


def _restore(snapshot: dict[Path, tuple[bytes | None, int | None]]) -> None:
    for path, (content, mode) in reversed(snapshot.items()):
        if content is None:
            path.unlink(missing_ok=True)
            continue
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".collective.rollback")
        temporary.write_bytes(content)
        os.chmod(temporary, mode or 0o600)
        temporary.replace(path)


def _save_manifest(repository: Repository, manifest: dict) -> None:
    _atomic_text(repository.installation_path, json.dumps(manifest, indent=2) + "\n")


def _git_ok(path: Path, *args: str) -> bool:
    completed = subprocess.run(
        ["git", "-C", os.fspath(path), *args], capture_output=True, text=True, timeout=5
    )
    return completed.returncode == 0


def _worktrees(repository: Repository) -> list[Path]:
    """Every checkout of the repository that still exists, the main one first."""
    listing = subprocess.run(
        ["git", "-C", os.fspath(repository.worktree), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        timeout=5,
    ).stdout
    found = []
    for block in listing.split("\n\n"):
        lines = block.splitlines()
        if not lines or not lines[0].startswith("worktree "):
            continue
        if any(line == "bare" or line.startswith("prunable") for line in lines[1:]):
            continue
        found.append(Path(lines[0].removeprefix("worktree ")))
    return found or [repository.worktree]


def _project_root(repository: Repository) -> Path:
    return _worktrees(repository)[0].resolve()


def _refuse_committed(root: Path, relative: str) -> None:
    if _git_ok(root, "ls-files", "--error-unmatch", "--", relative):
        raise CollectiveError(
            "INVALID_STATE",
            f"{relative} is committed in this repository; Collective's entries hold paths "
            "from this machine and cannot go into a committed file",
        )


def _exclude_plan(repository: Repository, root: Path, line: str) -> dict | None:
    """The `info/exclude` line that keeps `line` out of Git, or None if Git ignores it already."""
    if _git_ok(root, "check-ignore", "-q", "--", line):
        return None
    return {"path": os.fspath(repository.common_git_dir / "info" / "exclude"), "line": line}


def _add_exclude(exclude: dict | None) -> None:
    if not exclude:
        return
    path = Path(exclude["path"])
    original = path.read_text(encoding="utf-8") if path.exists() else ""
    separator = "" if not original or original.endswith("\n") else "\n"
    _atomic_text(path, original + separator + exclude["line"] + "\n")


def _without_exclude(exclude: dict | None) -> tuple[Path, str] | None:
    """The exclude file with the line this installer added taken back out."""
    if not exclude:
        return None
    path = Path(exclude["path"])
    if not path.exists():
        return None
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.rstrip("\n") == exclude["line"]:
            del lines[index]
            return path, "".join(lines)
    return None


def _link_worktrees(repository: Repository, target: Path) -> tuple[list[str], list[str]]:
    """Point every linked worktree's `.codex` at the main checkout's.

    Returns the links made now and the worktrees left alone because they hold a `.codex` of
    their own. A worktree already linked to `target` is neither.
    """
    made, skipped = [], []
    for worktree in _worktrees(repository)[1:]:
        if not worktree.is_dir():
            continue
        link = worktree / target.name
        if link.is_symlink() and Path(os.readlink(link)) == target:
            continue
        if link.is_symlink() or link.exists():
            skipped.append(os.fspath(worktree))
            continue
        link.symlink_to(target, target_is_directory=True)
        made.append(os.fspath(link))
    return made, skipped


def _worktree_links(repository: Repository, target: Path) -> list[Path]:
    return [
        worktree / target.name
        for worktree in _worktrees(repository)[1:]
        if (worktree / target.name).is_symlink()
        and Path(os.readlink(worktree / target.name)) == target
    ]


def _command(executable: str, vendor: str, common: str) -> list[str]:
    return [executable, "hook", "--vendor", vendor, "--git-common-dir", common]


def _git_hook_plan(executable: str, repository: Repository) -> dict:
    configured = subprocess.run(
        ["git", "-C", os.fspath(repository.worktree), "config", "--get", "core.hooksPath"],
        capture_output=True,
        text=True,
        timeout=2,
    ).stdout.strip()
    if configured:
        directory = Path(configured)
        if not directory.is_absolute():
            directory = repository.worktree / directory
    else:
        directory = repository.common_git_dir / "hooks"
    path = directory.resolve() / "post-commit"
    block = (
        f"# BEGIN COLLECTIVE {repository.repo_id}\n"
        f"{shlex.quote(executable)} git-post-commit --repo . >/dev/null 2>&1 || true\n"
        f"# END COLLECTIVE {repository.repo_id}\n"
    )
    return {"path": os.fspath(path), "block": block}


def _codex_block(executable: str, repository: Repository) -> str:
    common = os.fspath(repository.common_git_dir)
    args = ["mcp", "--vendor", "codex", "--git-common-dir", common]
    hook = shlex.join(_command(executable, "codex", common))
    matcher = "^mcp__collective__(" + "|".join(TOOL_NAMES) + ")$"
    lines = [
        f"# BEGIN COLLECTIVE {repository.repo_id}",
        "[mcp_servers.collective]",
        f"command = {json.dumps(executable)}",
        f"args = {json.dumps(args)}",
        "enabled = true",
        "required = true",
        'default_tools_approval_mode = "prompt"',
    ]
    for tool in TOOL_NAMES:
        lines += [f"[mcp_servers.collective.tools.{tool}]", 'approval_mode = "approve"']
    lines += [
        "[[hooks.SessionStart]]",
        'matcher = "startup|resume|clear|compact"',
        "[[hooks.SessionStart.hooks]]",
        'type = "command"',
        f"command = {json.dumps(hook)}",
        "timeout = 2",
        "additionalContextLimit = 3000",
        "[[hooks.PreToolUse]]",
        f"matcher = {json.dumps(matcher)}",
        "[[hooks.PreToolUse.hooks]]",
        'type = "command"',
        f"command = {json.dumps(hook)}",
        "timeout = 2",
        "[[hooks.SessionEnd]]",
        "[[hooks.SessionEnd.hooks]]",
        'type = "command"',
        f"command = {json.dumps(hook)}",
        "timeout = 2",
        f"# END COLLECTIVE {repository.repo_id}",
    ]
    return "\n".join(lines) + "\n"


def _claude_entries(executable: str, repository: Repository) -> tuple[dict, dict]:
    common = os.fspath(repository.common_git_dir)
    mcp = {
        "type": "stdio",
        "command": executable,
        "args": ["mcp", "--vendor", "claude", "--git-common-dir", common],
    }
    hook_command = shlex.join(_command(executable, "claude", common))
    matcher = "^mcp__collective__(" + "|".join(TOOL_NAMES) + ")$"

    def hook(matcher_value: str | None = None) -> list[dict]:
        entry: dict[str, Any] = {
            "hooks": [{"type": "command", "command": hook_command, "timeout": 2}]
        }
        if matcher_value:
            entry["matcher"] = matcher_value
        return [entry]

    hooks = {
        "SessionStart": hook("startup|resume|clear|compact"),
        "PreToolUse": hook(matcher),
        "SessionEnd": hook(),
    }
    return mcp, hooks


def preview(
    client: str, repository: Repository, *, executable: str, config_home: Path | None = None
) -> dict:
    if client not in {"codex", "claude"}:
        raise invalid("client must be codex or claude")
    if not Path(executable).is_absolute():
        raise invalid("installed Collective executable must be an absolute path")
    home = config_home or Path.home()
    root = _project_root(repository)
    if client == "codex":
        path = root / ".codex" / "config.toml"
        return {
            "client": client,
            "scope": "project",
            "project": os.fspath(root),
            "files": [os.fspath(path)],
            "append": _codex_block(executable, repository),
            "scope_consequence": "Written into this repository's own .codex/config.toml, so Codex loads it in this project only. Codex reads a project's config only once you have trusted the project, and asks you once to approve the three hooks. Each linked worktree gets a .codex link to the main checkout; run install --apply again after adding a worktree.",
            "permission_consequence": "Only the exact twelve Collective MCP tools are auto-approved so the identity hook can rewrite their arguments.",
            "hook_coverage": "Lifecycle hooks establish identity and inject bounded board context; host-native subagents may share the root session identity.",
            "sqlite_requirement": "The installed Python must link SQLite 3.51.3 or newer.",
            "worker_consequence": "Workers remain disabled unless explicitly launched; live Claude work requires credentials, network authorization, and per-job/run budgets.",
            "git_hook": _git_hook_plan(executable, repository),
        }
    mcp, hooks = _claude_entries(executable, repository)
    return {
        "client": client,
        "scope": "project",
        "project": os.fspath(root),
        "files": [
            os.fspath(home / ".claude.json"),
            os.fspath(root / ".claude" / "settings.local.json"),
        ],
        "mcp": mcp,
        "hooks": hooks,
        "scope_consequence": "The server is added for this project only (Claude Code's local scope, under this project's path in ~/.claude.json) and the hooks go into this repository's .claude/settings.local.json. Sessions in linked worktrees read both from the main checkout.",
        "permission_consequence": "Only the exact twelve Collective MCP tools are matched for identity injection.",
        "hook_coverage": "Lifecycle hooks establish identity and inject bounded board context; native subagents are aggregated under the host identity in v1.",
        "sqlite_requirement": "The installed Python must link SQLite 3.51.3 or newer.",
        "worker_consequence": "Workers remain disabled unless explicitly launched; live Claude work requires credentials, network authorization, and per-job/run budgets.",
        "git_hook": _git_hook_plan(executable, repository),
    }


def _global_codex_entry(home: Path) -> bool:
    path = home / ".codex" / "config.toml"
    return path.exists() and bool(
        re.search(r"(?m)^\[mcp_servers\.collective\]$", path.read_text(encoding="utf-8"))
    )


def apply(
    client: str, repository: Repository, *, executable: str, config_home: Path | None = None
) -> dict:
    plan = preview(client, repository, executable=executable, config_home=config_home)
    manifest = require_enrolled(repository)
    home = config_home or Path.home()
    root = Path(plan["project"])
    codex_dir = root / ".codex"
    existing_owned = manifest.setdefault("clients", {}).get(client)
    if existing_owned:
        if existing_owned.get("plan") == plan:
            result = {"changed": False, "client": client, "files": plan["files"]}
            if client == "codex":
                # A worktree added since the last run has no link yet. Running install again
                # is how it gets one.
                made, skipped = _link_worktrees(repository, codex_dir)
                result |= {
                    "changed": bool(made),
                    "linked_worktrees": made,
                    "skipped_worktrees": skipped,
                }
            return result
        raise CollectiveError(
            "INVALID_STATE",
            "a different installation for this client is already recorded "
            "(an older release installed for every project); run "
            f"`collective uninstall --client {client}` for this repository, then install again",
        )
    hook = plan["git_hook"]
    hook_path = Path(hook["path"])
    hook_original = hook_path.read_text(encoding="utf-8") if hook_path.exists() else "#!/bin/sh\n"
    config_paths = [Path(path) for path in plan["files"]]
    owned_file = ".codex/config.toml" if client == "codex" else ".claude/settings.local.json"
    _refuse_committed(root, owned_file)
    # Asked before anything is written: afterwards Git would be judging a path that exists.
    exclude = _exclude_plan(repository, root, ".codex" if client == "codex" else owned_file)
    snapshot = _snapshot(
        [
            *config_paths,
            hook_path,
            repository.installation_path,
            *([Path(exclude["path"])] if exclude else []),
        ]
    )
    made_directory = client == "codex" and not codex_dir.exists()
    links: list[str] = []
    skipped: list[str] = []
    try:
        if client == "codex":
            if _global_codex_entry(home):
                raise CollectiveError(
                    "INVALID_STATE",
                    "Codex's config for every project (~/.codex/config.toml) already has a "
                    "collective entry; remove it first, or it loads in every project",
                )
            path = config_paths[0]
            original = path.read_text(encoding="utf-8") if path.exists() else ""
            try:
                tomllib.loads(original or "")
            except tomllib.TOMLDecodeError as exc:
                raise invalid("refusing malformed Codex TOML") from exc
            if re.search(r"(?m)^\[mcp_servers\.collective\]$", original):
                raise CollectiveError("INVALID_STATE", "Codex already has a collective MCP entry")
            separator = "" if not original or original.endswith("\n") else "\n"
            _atomic_text(path, original + separator + plan["append"])
        else:
            mcp_path, settings_path = config_paths
            loaded = []
            for path in (mcp_path, settings_path):
                if path.exists():
                    try:
                        loaded.append(json.loads(path.read_text(encoding="utf-8")))
                    except json.JSONDecodeError as exc:
                        raise invalid(f"refusing malformed JSON: {path}") from exc
                else:
                    loaded.append({})
            mcp_config, settings = loaded
            if "collective" in mcp_config.get("mcpServers", {}):
                raise CollectiveError(
                    "INVALID_STATE",
                    "Claude Code already has a collective server for every project (user "
                    "scope); remove it first, or it loads in every project",
                )
            project = mcp_config.setdefault("projects", {}).setdefault(plan["project"], {})
            if "collective" in project.get("mcpServers", {}):
                raise CollectiveError("INVALID_STATE", "Claude already has a collective MCP entry")
            project.setdefault("mcpServers", {})["collective"] = plan["mcp"]
            hooks = settings.setdefault("hooks", {})
            for event, entries in plan["hooks"].items():
                hooks.setdefault(event, []).extend(entries)
            _atomic_text(mcp_path, json.dumps(mcp_config, indent=2) + "\n")
            _atomic_text(settings_path, json.dumps(settings, indent=2) + "\n")
        if f"# BEGIN COLLECTIVE {repository.repo_id}" not in hook_original:
            separator = "" if hook_original.endswith("\n") else "\n"
            _atomic_text(hook_path, hook_original + separator + hook["block"])
            hook_path.chmod(hook_path.stat().st_mode | 0o111)
        _add_exclude(exclude)
        if client == "codex":
            links, skipped = _link_worktrees(repository, codex_dir)
        manifest["clients"][client] = {"plan": plan, "exclude": exclude}
        _save_manifest(repository, manifest)
    except Exception:
        for link in links:
            Path(link).unlink(missing_ok=True)
        _restore(snapshot)
        if made_directory and codex_dir.is_dir() and not any(codex_dir.iterdir()):
            codex_dir.rmdir()
        raise
    result = {"changed": True, "client": client, "files": plan["files"]}
    if client == "codex":
        result |= {"linked_worktrees": links, "skipped_worktrees": skipped}
    return result


def uninstall(client: str, repository: Repository) -> dict:
    """Take back exactly what `apply` recorded, wherever that release wrote it.

    A record with no `project` came from a release that installed for every project (the
    client's files in the home folder); it is removed from there.
    """
    manifest = require_enrolled(repository)
    owned = manifest.get("clients", {}).get(client)
    if not owned:
        return {"changed": False, "client": client, "conflicts": []}
    plan = owned["plan"]
    project = plan.get("project")
    conflicts = []
    writes: dict[Path, str] = {}
    deletes: list[Path] = []
    if client == "codex":
        path = Path(plan["files"][0])
        content = path.read_text(encoding="utf-8") if path.exists() else ""
        if plan["append"] not in content:
            conflicts.append(os.fspath(path))
        else:
            remaining = content.replace(plan["append"], "", 1)
            if project and not remaining.strip():
                # The file held nothing but the Collective block: it goes with it.
                deletes.append(path)
            else:
                writes[path] = remaining
    else:
        mcp_path, settings_path = map(Path, plan["files"])
        try:
            mcp_config = json.loads(mcp_path.read_text())
            settings = json.loads(settings_path.read_text())
        except (OSError, json.JSONDecodeError):
            conflicts.extend(plan["files"])
        else:
            holder = mcp_config.get("projects", {}).get(project, {}) if project else mcp_config
            if holder.get("mcpServers", {}).get("collective") != plan["mcp"]:
                conflicts.append(os.fspath(mcp_path))
            else:
                del holder["mcpServers"]["collective"]
            for event, expected_entries in plan["hooks"].items():
                current_entries = settings.get("hooks", {}).get(event, [])
                if any(entry not in current_entries for entry in expected_entries):
                    conflicts.append(os.fspath(settings_path))
                    break
            else:
                for event, expected_entries in plan["hooks"].items():
                    for entry in expected_entries:
                        settings["hooks"][event].remove(entry)
                    if not settings["hooks"][event]:
                        del settings["hooks"][event]
                if project and not settings["hooks"]:
                    del settings["hooks"]
            if not conflicts:
                writes[mcp_path] = json.dumps(mcp_config, indent=2) + "\n"
                if project and not settings:
                    deletes.append(settings_path)
                else:
                    writes[settings_path] = json.dumps(settings, indent=2) + "\n"
    other_clients = set(manifest.get("clients", {})) - {client}
    if not other_clients:
        hook = plan["git_hook"]
        hook_path = Path(hook["path"])
        hook_content = hook_path.read_text(encoding="utf-8") if hook_path.exists() else ""
        if hook["block"] not in hook_content:
            conflicts.append(os.fspath(hook_path))
        else:
            writes[hook_path] = hook_content.replace(hook["block"], "", 1)
    if conflicts:
        return {"changed": False, "client": client, "conflicts": conflicts}
    exclude = _without_exclude(owned.get("exclude"))
    if exclude:
        writes[exclude[0]] = exclude[1]
    codex_dir = Path(project) / ".codex" if project and client == "codex" else None
    links = _worktree_links(repository, codex_dir) if codex_dir and deletes else []
    snapshot = _snapshot([*writes, *deletes, repository.installation_path])
    try:
        for path, content in writes.items():
            _atomic_text(path, content)
        for path in deletes:
            path.unlink(missing_ok=True)
        del manifest["clients"][client]
        _save_manifest(repository, manifest)
    except Exception:
        _restore(snapshot)
        raise
    if codex_dir and deletes and codex_dir.is_dir() and not any(codex_dir.iterdir()):
        # Nothing else lives there, so the folder and the worktree links to it go too. Had the
        # folder held other project config, the links would still be carrying that.
        codex_dir.rmdir()
        for link in links:
            link.unlink(missing_ok=True)
    return {"changed": True, "client": client, "conflicts": []}
