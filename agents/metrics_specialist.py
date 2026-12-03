"""metrics-specialist: an A2A agent over the prometheus MCP server.

Runs a fixed signal sheet (availability, throughput, error rate, p99 split by
step, restart changes, memory vs limit, dependency latency) and one range query
so the onset has a timestamp. No pod restarts does not mean no incident: this
agent is the only one that can see a pure latency regression.
"""
from __future__ import annotations

import json
import logging
import os
import time

import uvicorn

from mesh import config
from mesh.a2a import A2AServer, agent_card, message_payload, new_id
from mesh.audit import Audit, read_records
from mesh.diagnosis import ROOT_CAUSE_KEYS, apply_llm_review, metrics_hypotheses, num
from mesh.llm import chat_json
from mesh.mcp_client import MCPClient

AGENT = "metrics-specialist"
SKILL_ID = "diagnose_metrics"
NS = config.CONFIG["namespace"]

logging.basicConfig(level=logging.INFO, format='{"level":"%(levelname)s","agent":"metrics-specialist","msg":"%(message)s"}')
log = logging.getLogger(AGENT)

SYSTEM = (
    "You are an SRE looking at Prometheus results. Choose exactly one root cause key from the allowed list "
    "using only the numbers given. Latency without restarts or errors means a slow dependency, not a crash. "
    'Reply as JSON: {"key": "...", "confidence": 0.0-1.0, "reason": "<=240 chars"}.'
)

P99_RANGE_QUERY = (
    "histogram_quantile(0.99, sum by (le) "
    '(rate(checkout_request_duration_seconds_bucket{step="total"}[5m])))'
)

# name -> (PromQL, multiplier to get the unit in the name)
SIGNAL_QUERIES: dict[str, tuple[str, float]] = {
    "checkout_up": (f'min(up{{namespace="{NS}",pod=~"checkout-api.*"}})', 1),
    "rps": ("sum(rate(checkout_requests_total[5m]))", 1),
    "error_rate": (
        # `or vector(0)`: a counter with no errors yet has no series at all,
        # which would otherwise read as "unknown" instead of "zero errors".
        '(sum(rate(checkout_requests_total{status="error"}[5m])) or vector(0)) '
        "/ clamp_min(sum(rate(checkout_requests_total[5m])), 0.000001)",
        1,
    ),
    "p99_ms": (
        "histogram_quantile(0.99, sum by (le) "
        '(rate(checkout_request_duration_seconds_bucket{step="total"}[5m])))',
        1000,
    ),
    "payments_leg_p99_ms": (
        "histogram_quantile(0.99, sum by (le) "
        '(rate(checkout_request_duration_seconds_bucket{step="payments"}[5m])))',
        1000,
    ),
    "payments_p99_ms": (
        "histogram_quantile(0.99, sum by (le) (rate(payments_charge_duration_seconds_bucket[5m])))",
        1000,
    ),
    "dependency_up": ("avg(checkout_dependency_up)", 1),
    "restarts_15m": (
        f'max(changes(process_start_time_seconds{{namespace="{NS}",pod=~"checkout-api.*"}}[15m]))',
        1,
    ),
    "memory_max_mb": (
        "max(max_over_time(container_memory_working_set_bytes"
        f'{{namespace="{NS}",pod=~"checkout-api.*",container="checkout-api"}}[15m])) / 1048576',
        1,
    ),
    "memory_limit_mb": (
        "max(container_spec_memory_limit_bytes"
        f'{{namespace="{NS}",pod=~"checkout-api.*"}}) / 1048576',
        1,
    ),
    "payments_extra_latency_ms": ("max(payments_config_extra_latency_ms)", 1),
}


def _first_value(payload: dict) -> float | None:
    result = payload.get("result") or []
    if not result:
        return None
    try:
        return float(result[0]["value"][1])
    except (KeyError, IndexError, TypeError, ValueError):
        return None


async def handle(message: dict, task_id: str) -> dict:
    payload = message_payload(message)
    alert = payload.get("alert") or {}
    incident_id = payload.get("incident_id") or "-"

    audit = Audit(incident_id)
    started = time.perf_counter()
    stats = {"tokens_in": 0, "tokens_out": 0}
    audit.log("specialist.start", agent=AGENT, task_id=task_id, service=alert.get("service"))

    signals: dict = {}
    unavailable: list[str] = []
    async with MCPClient(config.CONFIG["mcp"]["prometheus"]["name"], config.mcp_url("prometheus"), audit) as mcp:
        tools = await mcp.list_tools()
        for name, (query, multiplier) in SIGNAL_QUERIES.items():
            try:
                response = await mcp.call("instant_query", {"query": query})
            except Exception as exc:
                unavailable.append(f"{name}: {exc}")
                continue
            value = _first_value(response)
            value = None if value is None else round(value * multiplier, 3)
            signals[name] = value

        now = time.time()
        try:
            series = await mcp.call(
                "range_query",
                {
                    "query": P99_RANGE_QUERY,
                    "start": str(int(now - 1200)),
                    "end": str(int(now)),
                    "step": "30s",
                },
            )
            points = []
            for entry in series.get("result") or []:
                for ts, raw in entry.get("values") or []:
                    value = num(float(raw) * 1000)
                    if value is not None:
                        points.append([int(float(ts)), round(value, 1)])
            signals["p99_series_ms"] = points[-40:]
            # Onset: first point above the 500 ms threshold in the window.
            onset = next((p for p in points if p[1] > 500), None)
            signals["p99_onset_ts"] = onset[0] if onset else None
        except Exception as exc:
            unavailable.append(f"p99_series: {exc}")

    hypotheses = metrics_hypotheses(signals)
    if config.CONFIG.get("use_llm", True):
        verdict = await chat_json(
            json.dumps(
                {
                    "alert": alert,
                    "signals": {k: v for k, v in signals.items() if k != "p99_series_ms"},
                    "rule_hypotheses": hypotheses,
                    "allowed_keys": ROOT_CAUSE_KEYS,
                },
                default=str,
            )[:5000],
            audit=audit,
            purpose="metrics-hypothesis-review",
            system=SYSTEM,
            stats=stats,
        )
        hypotheses = apply_llm_review(hypotheses, verdict, source="llm")

    records = read_records(incident_id=incident_id)
    tool_calls = sum(
        1 for record in records if record.get("event") == "tool_call" and record.get("pid") == os.getpid()
    )
    finding = {
        "agent": AGENT,
        "incident_id": incident_id,
        "signals": signals,
        "hypotheses": hypotheses,
        "queries": {name: query for name, (query, _) in SIGNAL_QUERIES.items()},
        "unavailable": unavailable,
        "mcp_tools_available": tools,
        "tool_calls": tool_calls,
        "tokens": stats,
        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
    }
    top = max(hypotheses, key=lambda h: h["confidence"]) if hypotheses else {"key": "unknown", "confidence": 0}
    summary = (
        f"metrics-specialist: {len(hypotheses)} hypotheses over {tool_calls} queries; "
        f"strongest is {top['key']} ({top['confidence']}); p99={signals.get('p99_ms')} ms, "
        f"error_rate={signals.get('error_rate')}, restarts_15m={signals.get('restarts_15m')}."
    )
    audit.log(
        "specialist.finish",
        agent=AGENT,
        task_id=task_id,
        tool_calls=tool_calls,
        duration_ms=finding["duration_ms"],
        top=top["key"],
        tokens_in=stats["tokens_in"],
        tokens_out=stats["tokens_out"],
    )
    log.info(summary)
    return {
        "state": "completed",
        "artifacts": [
            {
                "artifactId": new_id("art-"),
                "name": "finding",
                "parts": [{"kind": "data", "data": finding}, {"kind": "text", "text": summary}],
            }
        ],
        "message": summary,
    }


def build_card() -> dict:
    return agent_card(
        name=AGENT,
        description="Diagnoses service behaviour through the read-only prometheus MCP server.",
        url=config.agent_url("metrics"),
        skills=[
            {
                "id": SKILL_ID,
                "name": "Metrics diagnosis",
                "description": "Runs instant and range PromQL for availability, throughput, latency split, "
                "restarts and memory pressure; returns evidence-backed hypotheses.",
                "tags": ["prometheus", "mcp", "read-only", "latency"],
                "examples": ["checkout p99 is 1.8s but nothing restarted"],
                "inputModes": ["application/json"],
                "outputModes": ["application/json"],
            }
        ],
    )


def main() -> None:
    server = A2AServer(build_card(), handle)
    log.info("listening on %s", config.agent_url("metrics"))
    uvicorn.run(server.app(), host="127.0.0.1", port=config.agent_port("metrics"), log_level="warning")


if __name__ == "__main__":
    main()
