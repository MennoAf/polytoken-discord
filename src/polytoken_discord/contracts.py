"""Verify that a Polytoken binary satisfies the bridge's required CLI and HTTP surfaces."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

REQUIRED_CLI_COMMANDS: tuple[str, ...] = ("sessions", "new", "continue")

REQUIRED_OPENAPI_ENDPOINTS: tuple[tuple[str, str], ...] = (
    ("get", "/health"),
    ("get", "/version"),
    ("get", "/sync"),
    ("get", "/state"),
    ("get", "/history"),
    ("post", "/client-context"),
    ("post", "/prompt"),
    ("post", "/interrogative/{id}/respond"),
    ("post", "/turn/cancel"),
    ("post", "/terminate"),
)


def verify_cli_contract(commands_doc: dict[str, Any]) -> list[str]:
    """Return breaking CLI contract issues; extra subcommands are ignored."""
    if not isinstance(commands_doc, dict):
        return ["CLI commands export is not a JSON object."]
    raw_subcommands = commands_doc.get("subcommands")
    if not isinstance(raw_subcommands, list):
        return ["CLI commands export is missing 'subcommands' list."]
    available = {
        item.get("name")
        for item in raw_subcommands
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    }
    issues: list[str] = []
    for name in REQUIRED_CLI_COMMANDS:
        if name not in available:
            issues.append(f"Missing required CLI subcommand: {name}")
    return issues


def verify_openapi_contract(openapi_doc: dict[str, Any]) -> list[str]:
    """Return breaking HTTP API issues; additive endpoints and fields are ignored."""
    if not isinstance(openapi_doc, dict):
        return ["OpenAPI export is not a JSON object."]
    paths = openapi_doc.get("paths")
    if not isinstance(paths, dict):
        return ["OpenAPI export is missing 'paths' object."]
    issues: list[str] = []
    for method, path in REQUIRED_OPENAPI_ENDPOINTS:
        operations = paths.get(path)
        if not isinstance(operations, dict) or method not in operations:
            issues.append(f"Missing required daemon endpoint: {method.upper()} {path}")
    return issues


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(
            "Usage: python -m polytoken_discord.contracts <commands.json> <openapi.json>",
            file=sys.stderr,
        )
        return 2
    commands_doc = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    openapi_doc = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    issues = verify_cli_contract(commands_doc) + verify_openapi_contract(openapi_doc)
    if issues:
        for issue in issues:
            print(f"BREAKING: {issue}", file=sys.stderr)
        return 1
    print("All required CLI commands and OpenAPI endpoints are present.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
