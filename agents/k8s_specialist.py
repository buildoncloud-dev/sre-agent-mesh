"""kubernetes-specialist: an A2A agent over the k8s-readonly MCP server.

Investigation plan is fixed and evidence-first (this is a diagnoser, not a chat
agent): pods -> describe the worst pod -> events -> logs (current + previous) ->
deployments -> configmaps. The rule engine then turns those facts into
hypotheses; the LLM, if configured, may only annotate them.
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
from mesh.diagnosis import ROOT_CAUSE_KEYS, apply_llm_review, k8s_hypotheses
from mesh.llm import chat_json
from mesh.mcp_client import MCPClient

AGENT = "kubernetes-specialist"
SKILL_ID = "diagnose_kubernetes"

logging.basicConfig(level=logging.INFO, format='{"level":"%(levelname)s","agent":"kubernetes-specialist","msg":"%(message)s"}')
log = logging.getLogger(AGENT)

SYSTEM = (
    "You are a Kubernetes SRE. You receive a fact sheet collected with read-only kubectl calls. "
    "Choose exactly one root cause key from the allowed list, using only the facts given. "
    'Reply as JSON: {"key": "...", "confidence": 0.0-1.0, "reason": "<=240 chars"}.'
)


def _digest(facts: dict) -> dict:
    """Keep the prompt small and boring so the model cannot wander."""
    return {
        "pods": facts.get("pods")[:4],
        "deployments": facts.get("deployments"),
        "configmaps": facts.get("configmaps"),
        "events": facts.get("events")[-12:],
        "logs_current_tail": (facts.get("logs", {}).get("current") or "").splitlines()[-25:],
        "logs_previous_tail": (facts.get("logs", {}).get("previous") or "").splitlines()[-25:],
    }


async def handle(message: dict, task_id: str) -> dict:
    payload = message_payload(message)
    alert = payload.get("alert") or {}
    incident_id = payload.get("incident_id") or "-"
    namespace = alert.get("namespace") or config.CONFIG["namespace"]
    service = alert.get("service") or config.CONFIG["service"]

    audit = Audit(incident_id)
    started = time.perf_counter()
    stats = {"tokens_in": 0, "tokens_out": 0}
    audit.log("specialist.start", agent=AGENT, task_id=task_id, service=service)

    async with MCPClient(config.CONFIG["mcp"]["k8s"]["name"], config.mcp_url("k8s"), audit) as mcp:
        tools = await mcp.list_tools()
        pods_payload = await mcp.call("list_pods", {"namespace": namespace})
        all_pods = pods_payload.get("pods") or []
        pods = [p for p in all_pods if str(p.get("name", "")).startswith(service)] or all_pods
        targets = sorted(pods, key=lambda p: (-(p.get("restarts") or 0), p.get("name", "")))[:2]

        describe = ""
        if targets:
            described = await mcp.call("describe_pod", {"pod": targets[0]["name"], "namespace": namespace})
            describe = described.get("describe") or ""

        events_payload = await mcp.call("get_events", {"namespace": namespace, "limit": 50})
        events = [
            event
            for event in events_payload.get("events") or []
            if (event.get("type") or "").lower() == "warning"
            or any(token in str(event.get("object", "")) for token in (service, "payments-api"))
        ][-25:]

        current_logs, previous_logs = "", ""
        if targets:
            logs = await mcp.call(
                "get_logs", {"pod": targets[0]["name"], "namespace": namespace, "tail_lines": 80}
            )
            current_logs = "\n".join(logs.get("lines") or [])
            if (targets[0].get("restarts") or 0) > 0:
                previous = await mcp.call(
                    "get_logs",
                    {"pod": targets[0]["name"], "namespace": namespace, "previous": True, "tail_lines": 80},
                )
                previous_logs = "\n".join(previous.get("lines") or [])

        deployments_payload = await mcp.call("list_deployments", {"namespace": namespace})
        deployments = [
            deployment
            for deployment in deployments_payload.get("deployments") or []
            if deployment.get("name") in (service, "payments-api")
        ]

        configmaps = {}
        for name in ("checkout-config", "payments-config"):
            fetched = await mcp.call("get_configmap", {"name": name, "namespace": namespace})
            if fetched.get("name"):
                configmaps[name] = fetched

    facts = {
        "service": service,
        "namespace": namespace,
        "pods": pods,
        "pod_describe": describe[:4000],
        "events": events,
        "logs": {"current": current_logs[-4000:], "previous": previous_logs[-4000:]},
        "deployments": deployments,
        "configmaps": configmaps,
        "mcp_tools_available": tools,
    }

    hypotheses = k8s_hypotheses(facts)
    if config.CONFIG.get("use_llm", True):
        verdict = await chat_json(
            json.dumps(
                {
                    "alert": alert,
                    "facts": _digest(facts),
                    "rule_hypotheses": hypotheses,
                    "allowed_keys": ROOT_CAUSE_KEYS,
                },
                default=str,
            )[:7000],
            audit=audit,
            purpose="k8s-hypothesis-review",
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
        "service": service,
        "namespace": namespace,
        "facts": facts,
        "hypotheses": hypotheses,
        "tool_calls": tool_calls,
        "tokens": stats,
        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
    }
    top = max(hypotheses, key=lambda h: h["confidence"]) if hypotheses else {"key": "unknown", "confidence": 0}
    summary = (
        f"kubernetes-specialist: {len(hypotheses)} hypotheses over {tool_calls} read-only tool calls; "
        f"strongest is {top['key']} ({top['confidence']})."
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
        description="Diagnoses Kubernetes workloads through the read-only k8s-readonly MCP server.",
        url=config.agent_url("kubernetes"),
        skills=[
            {
                "id": SKILL_ID,
                "name": "Kubernetes diagnosis",
                "description": "Reads pods, describe output, events, logs, deployments and configmaps; "
                "returns evidence-backed hypotheses.",
                "tags": ["kubernetes", "mcp", "read-only"],
                "examples": ["checkout-api is in CrashLoopBackOff after a config change"],
                "inputModes": ["application/json"],
                "outputModes": ["application/json"],
            }
        ],
    )


def main() -> None:
    server = A2AServer(build_card(), handle)
    log.info("listening on %s", config.agent_url("kubernetes"))
    uvicorn.run(server.app(), host="127.0.0.1", port=config.agent_port("kubernetes"), log_level="warning")


if __name__ == "__main__":
    main()
