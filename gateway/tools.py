"""Paid tool catalog and implementations."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from gateway.pricing import ToolSpec

ALLOWED_HOSTS = {"api.github.com", "httpbin.org", "example.com"}
FETCH_TIMEOUT = 15.0


def load_catalog(path: Path | str) -> dict[str, ToolSpec]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    specs = {}
    for item in data["tools"]:
        spec = ToolSpec(
            name=item["name"],
            description=item["description"],
            price=item["price"],
            input_schema=item["input_schema"],
            asset=item.get("asset", ToolSpec.asset),
            payee=item.get("payee", ToolSpec.payee),
        )
        specs[spec.name] = spec
    return specs


def mcp_tool_definitions(specs: dict[str, ToolSpec]) -> list[dict[str, Any]]:
    """Render catalog entries as MCP tools/list objects (price visible to the model)."""
    return [
        {
            "name": spec.name,
            "description": f"{spec.description} [x402 price: {spec.amount} {spec.asset}]",
            "inputSchema": spec.input_schema,
            "annotations": {"readOnlyHint": spec.name.startswith(("demo__", "web__"))},
        }
        for spec in specs.values()
    ]


def execute_tool(name: str, arguments: dict[str, Any]) -> str:
    """Run an already-authorized tool. Raises ValueError on bad arguments."""
    if name == "demo__echo":
        return str(arguments.get("text", ""))
    if name == "demo__uppercase":
        return str(arguments.get("text", "")).upper()
    if name == "demo__sum":
        numbers = arguments.get("numbers")
        if not isinstance(numbers, list) or not all(
            isinstance(n, (int, float)) and not isinstance(n, bool) for n in numbers
        ):
            raise ValueError("numbers must be an array of numeric values")
        return json.dumps({"sum": sum(numbers)})
    if name == "web__fetch":
        url = str(arguments.get("url", ""))
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
            raise ValueError(f"URL host not allowlisted; allowed: {', '.join(sorted(ALLOWED_HOSTS))}")
        resp = httpx.get(url, timeout=FETCH_TIMEOUT, follow_redirects=False)
        return f"HTTP {resp.status_code}\n{resp.text[:4000]}"
    raise ValueError(f"unknown tool: {name}")
