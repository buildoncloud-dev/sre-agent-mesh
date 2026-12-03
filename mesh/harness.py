"""Shared harness used by `make demo` and `make eval`.

Keeps the demo and the eval on exactly the same code path to the commander, so a
green demo and a green eval mean the same thing.
"""
from __future__ import annotations

import asyncio
import statistics
import time
from pathlib import Path

import yaml

from . import config
from .a2a import A2AClient, task_data_parts, task_state
from .audit import read_records

ROOT = Path(config.CONFIG["root"])


def load_scenarios() -> list[dict]:
    data = yaml.safe_load((ROOT / "config" / "scenarios.yaml").read_text(encoding="utf-8"))
    return list(data["scenarios"])


def scenario_by_id(scenario_id: str) -> dict:
    for scenario in load_scenarios():
        if scenario["id"] == scenario_id:
            return scenario
    raise SystemExit(f"unknown scenario {scenario_id!r}")


def build_alert(scenario: dict, injection: dict) -> dict:
    """Alertmanager-shaped payload, with the injection facts attached.

    The injected_at / fault_kind fields are there so the timeline can start at
    the fault instead of at the alert; a real Alertmanager payload would not have
    them, which is called out in the README.
    """
    alert = dict(scenario["alert"])
    alert.update(
        {
            "service": config.CONFIG["service"],
            "namespace": config.CONFIG["namespace"],
            "started_at": injection.get("injected_at"),
            "injected_at": injection.get("injected_at"),
            "fault_kind": injection.get("kind"),
            "fault_detail": injection.get("detail"),
            "source": "prometheus-alertmanager",
            "fingerprint": f"{scenario['id']}-{int(time.time())}",
        }
    )
    return alert


async def check_agents_up(timeout: float = 30.0) -> list[dict]:
    """Poll for the cards: a just-started uvicorn can refuse the first connect."""
    deadline = time.time() + timeout
    last_error: Exception | None = None
    while True:
        try:
            cards = []
            for key in ("commander", "kubernetes", "metrics"):
                name = config.CONFIG["agents"][key]["name"]
                cards.append(await A2AClient(config.agent_url(key), name).get_card())
            return cards
        except Exception as exc:
            last_error = exc
            if time.time() >= deadline:
                raise RuntimeError(
                    f"agents were not reachable after {timeout:.0f}s: {last_error}"
                ) from last_error
            await asyncio.sleep(1.0)


async def run_incident(alert: dict, timeout: float = 300.0) -> dict:
    client = A2AClient(config.agent_url("commander"), "incident-commander")
    task = await client.send(
        text="Handle this alert end to end and return the incident report artifact.",
        data={"alert": alert},
        skill="handle_alert",
        timeout=timeout,
    )
    parts = task_data_parts(task)
    if not parts:
        raise RuntimeError(f"commander returned no data artifact (state={task_state(task)})")
    return parts[0]


def tool_stats(incident_id: str) -> dict:
    """Everything the README claims about cost and latency comes from here."""
    records = read_records(incident_id=incident_id)
    latencies = sorted(
        float(record.get("latency_ms") or 0)
        for record in records
        if record.get("event") == "tool_call"
    )
    tools = sorted({record.get("tool") for record in records if record.get("event") == "tool_call"})
    p95 = 0.0
    if latencies:
        p95 = latencies[min(len(latencies) - 1, int(round(0.95 * (len(latencies) - 1))))]
    return {
        "audit_records": len(records),
        "tool_calls": len(latencies),
        "distinct_tools": len(tools),
        "mean_tool_latency_ms": round(statistics.fmean(latencies), 1) if latencies else 0.0,
        "p95_tool_latency_ms": round(p95, 1),
        "llm_calls": sum(1 for record in records if record.get("event") == "llm_call"),
        "tools": tools,
    }


def score(scenario: dict, finding: dict) -> dict:
    postmortem_path = ROOT / finding["postmortem_path"]
    timeline_path = ROOT / finding["timeline_path"]
    text = postmortem_path.read_text(encoding="utf-8") if postmortem_path.exists() else ""
    expected = scenario["expect"]["root_cause_key"]
    missing = [term for term in scenario["expect"]["required_terms"] if term not in text]
    tool_calls = int((finding.get("stats") or {}).get("tool_calls", 0))
    return {
        "id": scenario["id"],
        "title": scenario["title"],
        "expected": expected,
        "actual": finding.get("root_cause_key"),
        "root_cause_ok": finding.get("root_cause_key") == expected,
        "terms_ok": not missing,
        "missing_terms": missing,
        "required_terms": len(scenario["expect"]["required_terms"]),
        "tool_calls": tool_calls,
        "min_tool_calls": scenario["expect"]["min_tool_calls"],
        "evidence_ok": tool_calls >= scenario["expect"]["min_tool_calls"],
        "timeline_ok": timeline_path.exists() and timeline_path.stat().st_size > 500,
        "duration_s": finding.get("duration_s"),
        "confidence": finding.get("confidence"),
        "decision_rule": finding.get("decision_rule"),
        "postmortem_chars": len(text),
        "evidence": finding.get("evidence") or [],
        "alternatives": finding.get("alternatives") or [],
        "signals": finding.get("signals") or {},
        "timeline_path": finding.get("timeline_path"),
        "postmortem_path": finding.get("postmortem_path"),
    }


def passed(result: dict) -> bool:
    return bool(
        result["root_cause_ok"]
        and result["terms_ok"]
        and result["evidence_ok"]
        and result["timeline_ok"]
    )
