"""prometheus MCP server: instant and range queries over the local Prometheus.

Read-only is enforced structurally: the only outbound calls are HTTP GETs to a
fixed base URL, and only /api/v1/query, /api/v1/query_range and /api/v1/targets
are reachable.
"""
from __future__ import annotations

import logging
import os

import httpx
from mcp.server.fastmcp import FastMCP

from .common import ToolError, dump

logging.basicConfig(level=logging.INFO, format='{"level":"%(levelname)s","server":"prometheus","msg":"%(message)s"}')
log = logging.getLogger("prometheus")

BASE_URL = os.getenv("PROMETHEUS_URL", "http://127.0.0.1:9090").rstrip("/")
ALLOWED_PATHS = {"/api/v1/query", "/api/v1/query_range", "/api/v1/targets"}
MAX_SERIES = 50

mcp = FastMCP("prometheus")
mcp.settings.host = os.getenv("MCP_HOST", "127.0.0.1")
mcp.settings.port = int(os.getenv("MCP_PORT", "9102"))


async def _get(path: str, params: dict) -> dict:
    if path not in ALLOWED_PATHS:
        raise ToolError(f"path {path!r} is not a read-only Prometheus endpoint")
    url = f"{BASE_URL}{path}"
    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            response = await client.get(url, params=params)
            response.raise_for_status()
            body = response.json()
    except httpx.HTTPError as exc:
        raise ToolError(f"prometheus request failed: {exc}") from exc
    if body.get("status") != "success":
        raise ToolError(f"prometheus returned {body.get('status')}: {body.get('error')}")
    return body.get("data") or {}


def _trim(data: dict) -> dict:
    result = data.get("result") or []
    return {
        "resultType": data.get("resultType"),
        "series_count": len(result),
        "result": result[:MAX_SERIES],
        "truncated": len(result) > MAX_SERIES,
    }


@mcp.tool()
async def instant_query(query: str, time: str = "") -> str:
    """Instant PromQL query at (optionally) an RFC3339 or unix timestamp."""
    params = {"query": query}
    if time:
        params["time"] = time
    return dump({"query": query, **_trim(await _get("/api/v1/query", params))})


@mcp.tool()
async def range_query(query: str, start: str, end: str, step: str = "15s") -> str:
    """Range PromQL query. start/end accept RFC3339 or unix seconds."""
    data = await _get(
        "/api/v1/query_range",
        {"query": query, "start": start, "end": end, "step": step},
    )
    return dump({"query": query, **_trim(data)})


@mcp.tool()
async def scrape_targets() -> str:
    """Scrape targets and their health: the fastest way to see a missing series."""
    data = await _get("/api/v1/targets", {"state": "any"})
    targets = [
        {
            "job": t.get("labels", {}).get("job"),
            "pod": t.get("labels", {}).get("pod"),
            "health": t.get("health"),
            "last_error": (t.get("lastError") or "")[:200],
        }
        for t in (data.get("activeTargets") or [])
    ]
    return dump({"count": len(targets), "targets": targets[:MAX_SERIES]})


if __name__ == "__main__":
    log.info("starting prometheus MCP on %s:%s -> %s", mcp.settings.host, mcp.settings.port, BASE_URL)
    mcp.run(transport="streamable-http")
