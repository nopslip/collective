"""Strict construction and validation for the opt-in Claude research adapter."""

from __future__ import annotations

import json
from typing import Any

from .errors import invalid
from .validation import safe_source_url, text


def command(executable: str, *, model: str, budget_cents: int, domains: list[str]) -> list[str]:
    if not executable.startswith("/"):
        raise invalid("Claude executable path must be absolute")
    allow = ["WebSearch", *[f"WebFetch(domain:{domain})" for domain in domains]]
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["summary", "findings", "uncertainties", "suggested_next_step"],
        "properties": {
            "summary": {"type": "string"},
            "findings": {"type": "array"},
            "uncertainties": {"type": "array"},
            "suggested_next_step": {"type": "string"},
        },
    }
    return [
        executable,
        "--bare",
        "--restricted",
        "--print",
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(schema, separators=(",", ":")),
        "--model",
        model,
        "--max-budget-usd",
        f"{budget_cents / 100:.2f}",
        "--permission-mode",
        "dontAsk",
        "--permission-prompts",
        "none",
        "--tools",
        "WebSearch,WebFetch",
        "--allowedTools",
        ",".join(allow),
        "--strict-mcp-config",
        "--mcp-config",
        "{}",
        "--disable-slash-commands",
        "--no-chrome",
        "--no-session-persistence",
    ]


def validate_result(value: Any, approved_domains: set[str]) -> dict:
    expected = {"summary", "findings", "uncertainties", "suggested_next_step"}
    if not isinstance(value, dict) or set(value) != expected:
        raise invalid("research result must contain exactly the four documented fields")
    summary = text(value["summary"], "summary", 2000)
    next_step = text(value["suggested_next_step"], "suggested_next_step", 1000)
    findings = value["findings"]
    uncertainties = value["uncertainties"]
    if (
        not isinstance(findings, list)
        or len(findings) > 10
        or not isinstance(uncertainties, list)
        or len(uncertainties) > 5
    ):
        raise invalid("research result collection exceeds its item limit")
    clean_findings = []
    for finding in findings:
        if not isinstance(finding, dict) or set(finding) != {"claim", "source_urls"}:
            raise invalid("finding shape is invalid")
        urls = finding["source_urls"]
        if not isinstance(urls, list) or len(urls) > 5:
            raise invalid("finding source URL limit exceeded")
        clean_findings.append(
            {
                "claim": text(finding["claim"], "claim", 1000),
                "source_urls": [safe_source_url(url, approved_domains) for url in urls],
            }
        )
    clean = {
        "summary": summary,
        "findings": clean_findings,
        "uncertainties": [text(item, "uncertainty", 1000) for item in uncertainties],
        "suggested_next_step": next_step,
    }
    if len(json.dumps(clean, separators=(",", ":"), ensure_ascii=False).encode()) > 12 * 1024:
        raise invalid("research result exceeds 12 KiB")
    return clean
