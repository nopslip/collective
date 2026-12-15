from __future__ import annotations

import json
import shlex
import subprocess
import tomllib

import pytest

import collective_board.installation as installation
from collective_board.database import initialize
from collective_board.errors import CollectiveError
from collective_board.installation import apply, preview, uninstall
from collective_board.repository import discover, enroll


def _git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout


def _status(root):
    return _git(root, "status", "--porcelain")


def _add_worktree(repo, tmp_path, name):
    path = tmp_path / name
    _git(repo.worktree, "worktree", "add", "-q", "-b", name, str(path))
    return path


def _second_repo(tmp_path):
    root = tmp_path / "second"
    subprocess.run(["git", "init", "-q", root], check=True)
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / "seed.txt").write_text("seed\n")
    _git(root, "add", "seed.txt")
    _git(root, "commit", "-qm", "seed")
    repository = discover(root)
    enroll(repository)
    initialize(repository.database_path)
    return repository


def test_codex_installs_into_the_project_and_never_the_home_config(repo, tmp_path):
    home = tmp_path / "home"
    global_config = home / ".codex" / "config.toml"
    global_config.parent.mkdir(parents=True)
    global_config.write_text('# keep me\nmodel = "example"\n')
    project_config = repo.worktree / ".codex" / "config.toml"

    plan = preview("codex", repo, executable="/opt/collective", config_home=home)
    assert plan["files"] == [str(project_config)]
    assert plan["project"] == str(repo.worktree)
    assert "^mcp__collective__(board_register|board_read|board_post|" in plan["append"]
    assert not project_config.exists()

    first = apply("codex", repo, executable="/opt/collective", config_home=home)
    second = apply("codex", repo, executable="/opt/collective", config_home=home)
    assert first["changed"] is True
    assert second["changed"] is False
    assert not (repo.collective_dir / "backups").exists()
    assert global_config.read_text() == '# keep me\nmodel = "example"\n'
    assert tomllib.loads(project_config.read_text())["mcp_servers"]["collective"]["required"]
    # The file holds paths from this machine, so Git must not offer to commit it.
    assert _status(repo.worktree) == ""
    post_commit = repo.common_git_dir / "hooks" / "post-commit"
    assert "git-post-commit --repo ." in post_commit.read_text()

    removed = uninstall("codex", repo)
    assert removed["changed"] is True
    assert not (repo.worktree / ".codex").exists()
    assert ".codex" not in (repo.common_git_dir / "info" / "exclude").read_text().splitlines()
    assert "COLLECTIVE" not in post_commit.read_text()
    assert repo.database_path.exists()
    assert global_config.read_text() == '# keep me\nmodel = "example"\n'


def test_codex_keeps_the_projects_own_config_around_the_block(repo, tmp_path):
    home = tmp_path / "home"
    project_config = repo.worktree / ".codex" / "config.toml"
    project_config.parent.mkdir()
    project_config.write_text('# keep me\nmodel = "example"\n')
    apply("codex", repo, executable="/opt/collective", config_home=home)
    assert tomllib.loads(project_config.read_text())["model"] == "example"
    uninstall("codex", repo)
    assert project_config.read_text() == '# keep me\nmodel = "example"\n'


def test_codex_links_every_worktree_including_ones_added_later(repo, tmp_path):
    home = tmp_path / "home"
    first_tree = _add_worktree(repo, tmp_path, "first-tree")
    own_config = _add_worktree(repo, tmp_path, "own-config")
    (own_config / ".codex").mkdir()

    result = apply("codex", repo, executable="/opt/collective", config_home=home)
    link = first_tree / ".codex"
    assert result["linked_worktrees"] == [str(link)]
    assert result["skipped_worktrees"] == [str(own_config)]
    assert link.is_symlink()
    assert (link / "config.toml").read_text() == (
        repo.worktree / ".codex" / "config.toml"
    ).read_text()
    assert _status(first_tree) == ""

    later = _add_worktree(repo, tmp_path, "later-tree")
    again = apply("codex", repo, executable="/opt/collective", config_home=home)
    assert again["changed"] is True
    assert again["linked_worktrees"] == [str(later / ".codex")]
    assert apply("codex", repo, executable="/opt/collective", config_home=home)["changed"] is False

    uninstall("codex", repo)
    assert not link.is_symlink()
    assert not (later / ".codex").is_symlink()
    assert (own_config / ".codex").is_dir()


def test_install_from_a_worktree_still_writes_to_the_main_checkout(repo, tmp_path):
    home = tmp_path / "home"
    tree = _add_worktree(repo, tmp_path, "tree")
    from_tree = discover(tree)
    plan = preview("codex", from_tree, executable="/opt/collective", config_home=home)
    assert plan["files"] == [str(repo.worktree / ".codex" / "config.toml")]
    claude = preview("claude", from_tree, executable="/opt/collective", config_home=home)
    assert claude["project"] == str(repo.worktree)


def test_codex_refuses_while_the_home_config_still_loads_it_everywhere(repo, tmp_path):
    home = tmp_path / "home"
    global_config = home / ".codex" / "config.toml"
    global_config.parent.mkdir(parents=True)
    global_config.write_text('[mcp_servers.collective]\ncommand = "/old"\n')
    with pytest.raises(CollectiveError, match="every project"):
        apply("codex", repo, executable="/opt/collective", config_home=home)
    assert not (repo.worktree / ".codex").exists()
    assert "codex" not in json.loads(repo.installation_path.read_text())["clients"]


def test_refuses_to_write_machine_paths_into_a_committed_file(repo, tmp_path):
    home = tmp_path / "home"
    config = repo.worktree / ".codex" / "config.toml"
    config.parent.mkdir()
    config.write_text('model = "shared"\n')
    _git(repo.worktree, "add", ".codex/config.toml")
    _git(repo.worktree, "commit", "-qm", "share codex config")
    with pytest.raises(CollectiveError, match="committed"):
        apply("codex", repo, executable="/opt/collective", config_home=home)
    assert config.read_text() == 'model = "shared"\n'


def test_claude_installs_for_the_project_only(repo, tmp_path):
    home = tmp_path / "home"
    claude_json = home / ".claude.json"
    home.mkdir()
    claude_json.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "theme": "dark"}))
    global_settings = home / ".claude" / "settings.json"
    global_settings.parent.mkdir()
    global_settings.write_text(json.dumps({"hooks": {}}))
    settings = repo.worktree / ".claude" / "settings.local.json"
    settings.parent.mkdir()
    unrelated = {"matcher": "Bash", "hooks": [{"type": "command", "command": "safe"}]}
    settings.write_text(
        json.dumps({"permissions": {"allow": ["Bash(ls)"]}, "hooks": {"PreToolUse": [unrelated]}})
    )

    result = apply("claude", repo, executable="/opt/collective", config_home=home)

    assert result["files"] == [str(claude_json), str(settings)]
    stored = json.loads(claude_json.read_text())
    # Not in the every-project server list, only under this project's path.
    assert list(stored["mcpServers"]) == ["other"]
    assert stored["theme"] == "dark"
    server = stored["projects"][str(repo.worktree)]["mcpServers"]["collective"]
    assert server["args"][-1] == str(repo.common_git_dir)
    assert json.loads(global_settings.read_text()) == {"hooks": {}}
    configured = json.loads(settings.read_text())
    assert unrelated in configured["hooks"]["PreToolUse"]
    assert set(configured["hooks"]) == {"SessionStart", "PreToolUse", "SessionEnd"}
    assert configured["permissions"] == {"allow": ["Bash(ls)"]}
    assert _status(repo.worktree) == ""
    assert not (repo.collective_dir / "backups").exists()

    uninstall("claude", repo)
    restored = json.loads(settings.read_text())
    assert restored == {
        "permissions": {"allow": ["Bash(ls)"]},
        "hooks": {"PreToolUse": [unrelated]},
    }
    assert (
        "collective"
        not in json.loads(claude_json.read_text())["projects"][str(repo.worktree)]["mcpServers"]
    )


def test_claude_uninstall_removes_a_settings_file_it_alone_filled(repo, tmp_path):
    home = tmp_path / "home"
    apply("claude", repo, executable="/opt/collective", config_home=home)
    settings = repo.worktree / ".claude" / "settings.local.json"
    assert settings.exists()
    uninstall("claude", repo)
    assert not settings.exists()
    exclude = (repo.common_git_dir / "info" / "exclude").read_text().splitlines()
    assert ".claude/settings.local.json" not in exclude


def test_claude_refuses_while_a_user_scope_server_loads_it_everywhere(repo, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {"collective": {"command": "x"}}}))
    with pytest.raises(CollectiveError, match="every project"):
        apply("claude", repo, executable="/opt/collective", config_home=home)
    assert not (repo.worktree / ".claude").exists()


def test_two_repositories_install_side_by_side(repo, tmp_path):
    home = tmp_path / "home"
    second = _second_repo(tmp_path)
    for client in ("codex", "claude"):
        assert apply(client, repo, executable="/opt/collective", config_home=home)["changed"]
        assert apply(client, second, executable="/opt/collective", config_home=home)["changed"]
    projects = json.loads((home / ".claude.json").read_text())["projects"]
    for repository in (repo, second):
        server = projects[str(repository.worktree)]["mcpServers"]["collective"]
        assert server["args"][-1] == str(repository.common_git_dir)
        block = (repository.worktree / ".codex" / "config.toml").read_text()
        assert str(repository.common_git_dir) in block
    uninstall("claude", repo)
    assert "collective" in projects[str(second.worktree)]["mcpServers"]
    assert (
        "collective"
        in json.loads((home / ".claude.json").read_text())["projects"][str(second.worktree)][
            "mcpServers"
        ]
    )


def _record_every_project_install(repo, home, client):
    """Leave the files and the record exactly as the release that installed for every project did."""
    plan = preview(client, repo, executable="/opt/collective", config_home=home)
    for key in ("scope", "project", "scope_consequence"):
        del plan[key]
    hook = plan["git_hook"]
    hook_path = repo.common_git_dir / "hooks" / "post-commit"
    hook_path.parent.mkdir(exist_ok=True)
    hook_path.write_text("#!/bin/sh\n" + hook["block"])
    if client == "codex":
        path = home / ".codex" / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('model = "example"\n' + plan["append"])
        plan["files"] = [str(path)]
    else:
        mcp_path = home / ".claude.json"
        settings_path = home / ".claude" / "settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        mcp_path.write_text(json.dumps({"mcpServers": {"collective": plan["mcp"]}}))
        settings_path.write_text(json.dumps({"hooks": plan["hooks"]}))
        plan["files"] = [str(mcp_path), str(settings_path)]
    manifest = json.loads(repo.installation_path.read_text())
    manifest["clients"][client] = {"plan": plan}
    repo.installation_path.write_text(json.dumps(manifest))


@pytest.mark.parametrize("client", ["codex", "claude"])
def test_an_every_project_install_from_an_older_release_moves_into_the_project(
    repo, tmp_path, client
):
    home = tmp_path / "home"
    _record_every_project_install(repo, home, client)

    with pytest.raises(CollectiveError, match="uninstall"):
        apply(client, repo, executable="/opt/collective", config_home=home)

    assert uninstall(client, repo) == {"changed": True, "client": client, "conflicts": []}
    if client == "codex":
        assert (home / ".codex" / "config.toml").read_text() == 'model = "example"\n'
    else:
        assert json.loads((home / ".claude.json").read_text()) == {"mcpServers": {}}
        assert json.loads((home / ".claude" / "settings.json").read_text()) == {"hooks": {}}

    assert apply(client, repo, executable="/opt/collective", config_home=home)["changed"] is True
    if client == "codex":
        assert "COLLECTIVE" in (repo.worktree / ".codex" / "config.toml").read_text()
        assert "COLLECTIVE" not in (home / ".codex" / "config.toml").read_text()
    else:
        stored = json.loads((home / ".claude.json").read_text())
        assert stored["mcpServers"] == {}
        assert "collective" in stored["projects"][str(repo.worktree)]["mcpServers"]


def test_uninstall_preserves_modified_owned_codex_entry(repo, tmp_path):
    home = tmp_path / "home"
    apply("codex", repo, executable="/opt/collective", config_home=home)
    config = repo.worktree / ".codex" / "config.toml"
    config.write_text(config.read_text().replace("required = true", "required = false"))
    result = uninstall("codex", repo)
    assert result["changed"] is False
    assert result["conflicts"] == [str(config)]
    assert "required = false" in config.read_text()
    assert "COLLECTIVE" in (repo.common_git_dir / "hooks" / "post-commit").read_text()


def test_apply_rolls_back_owned_files_after_partial_failure(repo, tmp_path, monkeypatch):
    home = tmp_path / "home"
    tree = _add_worktree(repo, tmp_path, "tree")
    exclude = repo.common_git_dir / "info" / "exclude"
    exclude_before = exclude.read_bytes() if exclude.exists() else None
    manifest_before = repo.installation_path.read_bytes()
    real_atomic = installation._atomic_text
    calls = []

    def fail_on_the_manifest(path, content):
        calls.append(path.name)
        if path == repo.installation_path:
            raise OSError("injected install failure")
        real_atomic(path, content)

    monkeypatch.setattr(installation, "_atomic_text", fail_on_the_manifest)
    with pytest.raises(OSError, match="injected install failure"):
        apply("codex", repo, executable="/opt/collective", config_home=home)

    # The failure came last, after the config, the Git hook, the exclude line and the link.
    assert calls == ["config.toml", "post-commit", "exclude", "installation.json"]
    assert not (repo.worktree / ".codex").exists()
    assert not (tree / ".codex").is_symlink()
    assert (exclude.read_bytes() if exclude.exists() else None) == exclude_before
    assert repo.installation_path.read_bytes() == manifest_before
    assert not (repo.common_git_dir / "hooks" / "post-commit").exists()
    assert not (repo.collective_dir / "backups").exists()


def test_claude_uninstall_preflights_all_owned_entries(repo, tmp_path):
    home = tmp_path / "home"
    apply("claude", repo, executable="/opt/collective", config_home=home)
    mcp_path = home / ".claude.json"
    settings_path = repo.worktree / ".claude" / "settings.local.json"
    settings = json.loads(settings_path.read_text())
    settings["hooks"]["SessionEnd"] = []
    settings_path.write_text(json.dumps(settings))

    result = uninstall("claude", repo)

    assert result["changed"] is False
    project = json.loads(mcp_path.read_text())["projects"][str(repo.worktree)]
    assert project["mcpServers"]["collective"]
    assert "claude" in json.loads(repo.installation_path.read_text())["clients"]


def test_paths_with_quotes_spaces_and_shell_characters_are_quoted(repo, tmp_path):
    home = tmp_path / "home with spaces"
    executable = '/Applications/Collective "Test"/$bin/collective'
    result = apply("codex", repo, executable=executable, config_home=home)
    assert result["changed"] is True
    config = tomllib.loads((repo.worktree / ".codex" / "config.toml").read_text())
    assert config["mcp_servers"]["collective"]["command"] == executable
    hook = (repo.common_git_dir / "hooks" / "post-commit").read_text()
    assert f"{shlex.quote(executable)} git-post-commit --repo ." in hook
