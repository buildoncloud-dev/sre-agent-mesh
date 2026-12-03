"""incident-commander: alert in, one attributed root cause and two documents out.

Flow
----
1. open the incident and record the alert in the audit log
2. discover both specialist agent cards (A2A discovery, not hard-coded skills)
3. delegate to both specialists concurrently with a `message/send` task
4. merge their hypotheses with the deterministic rules in mesh/diagnosis.py
5. render timeline.md (from the audit log) and postmortem.md (blameless draft)

The commander never touches kubectl or Prometheus itself: every fact arrives
through an A2A artifact produced by an MCP-backed specialist.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

import uvicorn

from mesh import config
from mesh.a2a import (
    A2AClient,
    A2AServer,
    agent_card,
    message_payload,
    new_id,
    task_data_parts,
    task_state,
)
from mesh.audit import Audit, read_records
from mesh.diagnosis import merge_and_decide
from mesh.llm import chat_json, enabled as llm_enabled
from mesh.postmortem import postmortem_md, timeline_md

AGENT = "incident-commander"

logging.basicConfig(level=logging.INFO, format='{"level":"%(levelname)s","agent":"incident-commander","msg":"%(message)s"}')
log = logging.getLogger(AGENT)

SYSTEM_REVIEW = (
    "You are the incident commander. You get both specialists' hypotheses with their evidence. "
    "Pick the single best supported root cause key from the allowed list. "
    'Reply as JSON: {"key": "...", "confidence": 0.0-1.0, "reason": "<=200 chars"}.'
)
SYSTEM_NARRATIVE = (
    "You are writing the summary section of a blameless postmortem. Use only the facts provided; "
    "do not invent numbers, people or timelines. Reply as JSON with keys: "
    '"summary" (<=120 words), "contributing_factors" (array of <=3 short strings), '
    '"action_items" (array of <=3 short strings).'
)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


async def _delegate(key: str, skill: str, alert: dict, incident_id: str, audit: Audit) -> dict:
    name = config.CONFIG["agents"][key]["name"]
    client = A2AClient(config.agent_url(key), name)
    started = time.perf_counter()
    try:
        task = await client.send(
            text=f"Diagnose the attached alert using the `{skill}` skill and return a finding artifact.",
            data={"alert": alert, "incident_id": incident_id},
            skill=skill,
        )
        parts = task_data_parts(task)
        finding = parts[0] if parts else {}
        audit.log(
            "delegation",
            target=name,
            skill=skill,
            state=task_state(task),
            latency_ms=round((time.perf_counter() - started) * 1000, 1),
            ok=True,
            tool_calls=finding.get("tool_calls", 0),
            tokens_in=(finding.get("tokens") or {}).get("tokens_in", 0),
            tokens_out=(finding.get("tokens") or {}).get("tokens_out", 0),
            hypotheses=[h.get("key") for h in finding.get("hypotheses") or []],
        )
        return finding
    except Exception as exc:
        audit.log(
            "delegation",
            target=name,
            skill=skill,
            latency_ms=round((time.perf_counter() - started) * 1000, 1),
            ok=False,
            error=f"{type(exc).__name__}: {exc}",
        )
        log.warning("delegation to %s failed: %s", name, exc)
        return {"agent": name, "error": str(exc), "hypotheses": [], "facts": {}, "signals": {}, "tool_calls": 0}


async def handle(message: dict, task_id: str) -> dict:
    payload = message_payload(message)
    alert = payload.get("alert") or {}
    incident_id = payload.get("incident_id") or f"inc-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}"

    audit = Audit(incident_id)
    opened = time.perf_counter()
    opened_at = _now_iso()
    audit.log("incident.opened", alert=alert, task_id=task_id, commander=AGENT)

    # 1. Discovery: read the cards instead of assuming skills exist.
    cards: dict[str, dict] = {}
    for key in ("kubernetes", "metrics"):
        name = config.CONFIG["agents"][key]["name"]
        try:
            card = await A2AClient(config.agent_url(key), name).get_card()
            cards[key] = card
            audit.log(
                "agent_card",
                agent=card.get("name"),
                url=card.get("url"),
                skills=[s.get("id") for s in card.get("skills") or []],
                ok=True,
            )
        except Exception as exc:
            audit.log("agent_card", agent=name, ok=False, error=f"{type(exc).__name__}: {exc}")

    # 2. Delegation: both specialists at once, each with the same alert context.
    k8s_finding, metrics_finding = await asyncio.gather(
        _delegate("kubernetes", "diagnose_kubernetes", alert, incident_id, audit),
        _delegate("metrics", "diagnose_metrics", alert, incident_id, audit),
    )

    facts = k8s_finding.get("facts") or {}
    signals = metrics_finding.get("signals") or {}

    # 3. Merge: deterministic rules decide, LLM review may annotate.
    diagnosis = merge_and_decide(k8s_finding, metrics_finding, facts=facts, signals=signals)
    stats = {"tokens_in": 0, "tokens_out": 0}
    narrative: dict | None = None

    if config.CONFIG.get("use_llm", True) and llm_enabled():
        verdict = await chat_json(
            json.dumps(
                {
                    "alert": alert,
                    "kubernetes": {
                        "hypotheses": k8s_finding.get("hypotheses"),
                        "pods": facts.get("pods"),
                        "configmaps": facts.get("configmaps"),
                    },
                    "metrics": {"signals": {k: v for k, v in signals.items() if k != "p99_series_ms"},
                                "hypotheses": metrics_finding.get("hypotheses")},
                    "allowed_keys": [
                        "bad_config_crashloop",
                        "oom_kill",
                        "slow_dependency",
                        "latency_regression",
                        "availability_loss",
                        "no_pod_fault",
                        "healthy",
                        "unknown",
                    ],
                },
                default=str,
            )[:9000],
            audit=audit,
            purpose="commander-review",
            system=SYSTEM_REVIEW,
            stats=stats,
        )
        if verdict:
            diagnosis = merge_and_decide(
                k8s_finding, metrics_finding, llm_verdict=verdict, facts=facts, signals=signals
            )

        narrative = await chat_json(
            json.dumps(
                {
                    "alert": alert,
                    "diagnosis": {
                        "root_cause_key": diagnosis["root_cause_key"],
                        "title": diagnosis["title"],
                        "rationale": diagnosis["rationale"],
                        "evidence": diagnosis["evidence"],
                    },
                    "signals": {k: v for k, v in signals.items() if k != "p99_series_ms"},
                },
                default=str,
            )[:6000],
            audit=audit,
            purpose="postmortem-narrative",
            system=SYSTEM_NARRATIVE,
            stats=stats,
        )

    duration_s = round(time.perf_counter() - opened, 2)
    audit.log(
        "incident.closed",
        root_cause_key=diagnosis["root_cause_key"],
        confidence=diagnosis["confidence"],
        decision_rule=diagnosis["decision_rule"],
        latency_ms=round(duration_s * 1000, 1),
    )

    # 4. Documents, built from the audit records that were just written.
    records = read_records(incident_id=incident_id)
    counts = {
        "tool_calls": sum(1 for r in records if r.get("event") == "tool_call"),
        "delegations": sum(1 for r in records if r.get("event") == "delegation"),
        "tokens_in": sum(int(r.get("tokens_in") or 0) for r in records if r.get("event") == "llm_call"),
        "tokens_out": sum(int(r.get("tokens_out") or 0) for r in records if r.get("event") == "llm_call"),
    }
    incident = {
        "id": incident_id,
        "alert": alert,
        "opened_at": opened_at,
        "duration_s": duration_s,
        "diagnosis": diagnosis,
        "evidence_counts": counts,
    }
    incident_dir = Path(config.CONFIG["out_dir"]) / "incidents" / incident_id
    incident_dir.mkdir(parents=True, exist_ok=True)
    timeline_path = incident_dir / "timeline.md"
    postmortem_path = incident_dir / "postmortem.md"
    timeline_path.write_text(timeline_md(incident, records, facts.get("events") or []), encoding="utf-8")
    postmortem_path.write_text(
        postmortem_md(incident, diagnosis, {"kubernetes": k8s_finding, "metrics": metrics_finding}, narrative),
        encoding="utf-8",
    )
    (incident_dir / "diagnosis.json").write_text(
        json.dumps(
            {"incident": incident, "findings": {"kubernetes": k8s_finding, "metrics": metrics_finding}},
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )

    root = Path(config.CONFIG["root"])
    timeline_rel = str(timeline_path.relative_to(root)).replace("\\", "/")
    postmortem_rel = str(postmortem_path.relative_to(root)).replace("\\", "/")
    summary = (
        f"Incident {incident_id}: root cause `{diagnosis['root_cause_key']}` "
        f"({diagnosis['title']}) at confidence {diagnosis['confidence']}, decided by "
        f"{diagnosis['decision_rule']} in {duration_s}s using {counts['tool_calls']} read-only tool calls. "
        f"Timeline: {timeline_rel} - postmortem: {postmortem_rel}"
    )
    result = {
        "incident_id": incident_id,
        "service": alert.get("service"),
        "namespace": alert.get("namespace"),
        "root_cause_key": diagnosis["root_cause_key"],
        "title": diagnosis["title"],
        "confidence": diagnosis["confidence"],
        "decision_rule": diagnosis["decision_rule"],
        "rationale": diagnosis["rationale"],
        "evidence": diagnosis["evidence"],
        "alternatives": diagnosis["alternatives"],
        "llm_note": diagnosis["llm_note"],
        "summary": summary,
        "duration_s": duration_s,
        "stats": counts,
        "signals": {k: v for k, v in signals.items() if k != "p99_series_ms"},
        "specialist_hypotheses": {
            "kubernetes": [h.get("key") for h in k8s_finding.get("hypotheses") or []],
            "metrics": [h.get("key") for h in metrics_finding.get("hypotheses") or []],
        },
        "timeline_path": timeline_rel,
        "postmortem_path": postmortem_rel,
        "llm_enabled": llm_enabled(),
    }
    log.info(summary)
    return {
        "state": "completed",
        "artifacts": [
            {
                "artifactId": new_id("art-"),
                "name": "incident-report",
                "parts": [{"kind": "data", "data": result}, {"kind": "text", "text": summary}],
            }
        ],
        "message": summary,
    }


def build_card() -> dict:
    return agent_card(
        name=AGENT,
        description="Incident commander: receives an alert, delegates to specialists over A2A, "
        "and writes the timeline plus a blameless postmortem draft.",
        url=config.agent_url("commander"),
        skills=[
            {
                "id": "handle_alert",
                "name": "Handle alert",
                "description": "Takes an alert payload, delegates to kubernetes-specialist and "
                "metrics-specialist concurrently, merges their findings and produces documents.",
                "tags": ["incident", "orchestration", "a2a"],
                "examples": ["checkout-api error rate above 20% for three minutes"],
                "inputModes": ["application/json"],
                "outputModes": ["application/json", "text/markdown"],
            }
        ],
    )


def main() -> None:
    server = A2AServer(build_card(), handle)
    log.info("listening on %s", config.agent_url("commander"))
    uvicorn.run(server.app(), host="127.0.0.1", port=config.agent_port("commander"), log_level="warning")


if __name__ == "__main__":
    main()
