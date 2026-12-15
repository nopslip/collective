"""Input normalization shared by service entry points."""

from __future__ import annotations

import json
import posixpath
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from .errors import invalid

PRINTABLE_OP = re.compile(r"^[\x20-\x7e]{1,128}$")
COMPONENT = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")
HOST = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
)


def text(value: object, field: str, maximum: int, *, byte_maximum: int | None = None) -> str:
    if not isinstance(value, str) or not value.strip():
        raise invalid(f"{field} must be nonblank text")
    if "\x00" in value or len(value) > maximum:
        raise invalid(f"{field} exceeds its allowed length")
    if byte_maximum is not None and len(value.encode("utf-8")) > byte_maximum:
        raise invalid(f"{field} exceeds its UTF-8 byte limit")
    return value


def op_id(value: object) -> str:
    if not isinstance(value, str) or not PRINTABLE_OP.fullmatch(value):
        raise invalid("op_id must be 1 to 128 printable ASCII characters")
    return value


def normalize_resource(resource: dict) -> tuple[str, str]:
    if not isinstance(resource, dict) or set(resource) != {"scope", "target"}:
        raise invalid("each resource must contain exactly scope and target")
    scope, target = resource["scope"], resource["target"]
    if scope == "component":
        if not isinstance(target, str):
            raise invalid("component target must be text")
        target = target.lower()
        if not COMPONENT.fullmatch(target):
            raise invalid("invalid component label")
        return scope, target
    if scope not in {"file", "directory"} or not isinstance(target, str):
        raise invalid("resource scope must be file, directory, or component")
    if len(target) > 1024 or not target or target.startswith(("/", "\\")):
        raise invalid("path target must be a non-root repository-relative path")
    if re.match(r"^[A-Za-z]:", target) or any(ord(char) < 32 for char in target):
        raise invalid("path target contains an invalid prefix or control character")
    target = target.replace("\\", "/")
    pieces = [part for part in target.split("/") if part not in {"", "."}]
    if not pieces or ".." in pieces:
        raise invalid("path target cannot be empty, root-wide, or contain '..'")
    return scope, posixpath.join(*pieces)


def resources(value: object) -> list[tuple[str, str]]:
    if not isinstance(value, list) or not 1 <= len(value) <= 50:
        raise invalid("resources must contain 1 to 50 entries")
    normalized = [normalize_resource(item) for item in value]
    if len(set(normalized)) != len(normalized):
        raise invalid("resources cannot contain duplicates")
    return normalized


def overlaps(left_scope: str, left: str, right_scope: str, right: str) -> bool:
    if left_scope == "component" or right_scope == "component":
        return left_scope == right_scope == "component" and left == right
    if left == right:
        return True
    left_parts, right_parts = left.split("/"), right.split("/")
    if left_scope == "directory" and right_parts[: len(left_parts)] == left_parts:
        return True
    return right_scope == "directory" and left_parts[: len(right_parts)] == right_parts


def domains(value: object) -> list[str]:
    if not isinstance(value, list) or len(value) > 20:
        raise invalid("allowed_domains must be a list of at most 20 hosts")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise invalid("allowed domain must be text")
        host = item.rstrip(".").lower()
        if not HOST.fullmatch(host) or ":" in host or "/" in host:
            raise invalid(f"invalid domain: {item}")
        result.append(host)
    if len(set(result)) != len(result):
        raise invalid("allowed_domains cannot contain duplicates")
    return result


def validate_scope(value: object, capability: str) -> str:
    expected = {"public_context", "allowed_domains", "resource_hints"}
    if not isinstance(value, dict) or set(value) != expected:
        raise invalid("scope must contain public_context, allowed_domains, and resource_hints")
    if not isinstance(value["public_context"], bool):
        raise invalid("public_context must be boolean")
    approved = domains(value["allowed_domains"])
    hints = resources(value["resource_hints"]) if value["resource_hints"] else []
    if capability == "research_web" and (not value["public_context"] or not approved):
        raise invalid("research_web requires public_context and at least one allowed domain")
    normalized = {
        "public_context": value["public_context"],
        "allowed_domains": approved,
        "resource_hints": [{"scope": scope, "target": target} for scope, target in hints],
    }
    return json.dumps(normalized, separators=(",", ":"), sort_keys=True)


def parse_cents(value: str) -> int:
    try:
        amount = Decimal(value)
    except (InvalidOperation, TypeError) as exc:
        raise invalid("money must be a decimal amount") from exc
    if not amount.is_finite() or amount <= 0 or amount.as_tuple().exponent < -2:
        raise invalid("money must be positive with at most two fractional digits")
    cents = amount * 100
    if cents != cents.to_integral_value():
        raise invalid("invalid money amount")
    return int(cents)


def safe_source_url(value: object, approved_domains: set[str]) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        raise invalid("source URL is invalid")
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
        raise invalid("source URL must be credential-free HTTP(S)")
    host = parsed.hostname.rstrip(".").lower()
    if host not in approved_domains:
        raise invalid("source URL is outside the approved domains")
    if host in {"localhost", "0.0.0.0", "::1"} or host.startswith("127."):
        raise invalid("loopback source URLs are not allowed")
    return value
