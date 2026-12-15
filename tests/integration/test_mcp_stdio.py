from __future__ import annotations

import sys

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from collective_board.constants import TOOL_NAMES


@pytest.mark.anyio
async def test_real_stdio_lists_exact_tools_and_reads(repo):
    target = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "collective_board.cli",
            "mcp",
            "--vendor",
            "codex",
            "--git-common-dir",
            str(repo.common_git_dir),
        ],
    )
    async with Client(target) as client:
        listing = await client.list_tools()
        assert {tool.name for tool in listing.tools} == set(TOOL_NAMES)
        registration = next(tool for tool in listing.tools if tool.name == "board_register")
        choices = registration.input_schema["properties"]["capabilities"]["anyOf"][0]["items"][
            "enum"
        ]
        assert set(choices) == {"code", "review", "research_web"}
        result = await client.call_tool("board_read", {"view": "overview"})
        assert result.is_error is False
        assert result.structured_content["ok"] is True
        assert result.structured_content["data"]["view"] == "overview"


@pytest.mark.anyio
@pytest.mark.parametrize("vendor", ["claude", "codex"])
async def test_server_advertises_board_rules_as_instructions(repo, vendor):
    target = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "collective_board.cli",
            "mcp",
            "--vendor",
            vendor,
            "--git-common-dir",
            str(repo.common_git_dir),
        ],
    )
    async with Client(target) as client:
        instructions = client.instructions or ""
        # Hosts (Claude Code included) put server instructions in the system prompt on
        # every turn, so the rules survive /clear, compaction, and deferred tool schemas.
        assert "call board_register" in instructions
        assert "board_claim" in instructions
        assert ("ToolSearch" in instructions) == (vendor == "claude")
