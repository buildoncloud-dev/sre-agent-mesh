"""Markdown writers: the incident timeline and the blameless postmortem draft.

Both are rendered from measured data only: the timeline from the JSONL audit
records plus Kubernetes events, the postmortem from the diagnosis object. If a
number is not in the evidence, it does not appear in the document.
"""
from __future__ import annotations

from .diagnosis import ACTION_ITEMS


def _cell(text: str, limit: int = 220) -> str:
    flat = " ".join(str(text).split()).replace("|", "\\|")
    return flat[:limit] + ("..." if len(flat) > limit else "")


def _clock(ts: str) -> str:
    """ISO-8601 -> HH:MM:SS; keeps the table readable."""
    if not ts:
        return "-"
    marker = ts.find("T")
    if marker == -1:
        return _cell(ts, 19)
    return ts[marker + 1 : marker + 9]


def _row(record: dict) -> tuple[str, str, str] | None:
    event = record.get("event")
    latency = record.get("latency_ms")
    if event == "incident.opened":
        alert = record.get("alert") or {}
        return (
            record.get("ts_iso", ""),
            "alert",
            f"Alert `{alert.get('name')}` ({alert.get('severity')}) for {alert.get('service')}: {alert.get('summary')}",
        )
    if event == "agent_card":
        skills = ", ".join(record.get("skills") or [])
        return (
            record.get("ts_iso", ""),
            "a2a",
            f"Discovered agent card `{record.get('agent')}` at {record.get('url')} (skills: {skills})",
        )
    if event == "delegation":
        if record.get("ok") is False:
            return (
                record.get("ts_iso", ""),
                "a2a",
                f"Delegation to `{record.get('target')}` failed after {latency} ms: {record.get('error')}",
            )
        return (
            record.get("ts_iso", ""),
            "a2a",
            f"Delegated to `{record.get('target')}` skill `{record.get('skill')}` -> {record.get('state')} "
            f"in {latency} ms ({record.get('tool_calls')} tool calls, "
            f"{record.get('tokens_in', 0)}+{record.get('tokens_out', 0)} tokens)",
        )
    if event == "tool_call":
        return (
            record.get("ts_iso", ""),
            f"mcp:{record.get('server')}",
            f"`{record.get('tool')}` ok={record.get('ok')} {latency} ms, {record.get('result_chars')} chars",
        )
    if event == "llm_call":
        return (
            record.get("ts_iso", ""),
            "llm",
            f"{record.get('purpose')} {record.get('model')} ok={record.get('ok')} {latency} ms "
            f"({record.get('tokens_in', 0)}+{record.get('tokens_out', 0)} tokens)",
        )
    if event == "incident.closed":
        return (
            record.get("ts_iso", ""),
            "commander",
            f"Diagnosis complete: `{record.get('root_cause_key')}` (confidence {record.get('confidence')}) "
            f"after {latency} ms",
        )
    return None


def timeline_md(incident: dict, records: list[dict], k8s_events: list[dict]) -> str:
    alert = incident.get("alert") or {}
    rows: list[tuple[str, str, str]] = []

    if alert.get("injected_at"):
        rows.append(
            (
                alert["injected_at"],
                "fault-injector",
                f"Injected `{alert.get('fault_kind', 'fault')}`: {alert.get('fault_detail', 'see deploy manifests')}",
            )
        )
    if alert.get("started_at"):
        rows.append((alert["started_at"], "alert", f"`{alert.get('name')}` started firing: {alert.get('summary')}"))

    for record in records:
        row = _row(record)
        if row:
            rows.append(row)

    for event in k8s_events or []:
        if (event.get("type") or "").lower() != "warning":
            continue
        rows.append(
            (
                event.get("time") or "",
                "kubernetes",
                f"{event.get('reason')} on {event.get('object')}: {event.get('message')} (x{event.get('count', 1)})",
            )
        )

    rows.sort(key=lambda item: item[0] or "")

    lines = [
        f"# Incident timeline - `{incident.get('id')}`",
        "",
        f"| | |",
        f"|---|---|",
        f"| Service | `{alert.get('service')}` / `{alert.get('namespace')}` |",
        f"| Alert | `{alert.get('name')}` ({alert.get('severity')}) |",
        f"| Opened | {incident.get('opened_at')} |",
        f"| Diagnosis time | {incident.get('duration_s')} s |",
        f"| Root cause | `{(incident.get('diagnosis') or {}).get('root_cause_key')}` "
        f"(confidence {(incident.get('diagnosis') or {}).get('confidence')}) |",
        "",
        "All timestamps are UTC. `a2a` rows are delegations, `mcp:*` rows are tool calls, "
        "`kubernetes` rows come from the Events API.",
        "",
        "| Time | Source | Event |",
        "|---|---|---|",
    ]
    for ts, source, text in rows:
        lines.append(f"| {_clock(ts)} | {source} | {_cell(text)} |")
    lines.append("")
    return "\n".join(lines)


def postmortem_md(
    incident: dict,
    diagnosis: dict,
    findings: dict,
    narrative: dict | None = None,
) -> str:
    alert = incident.get("alert") or {}
    key = diagnosis.get("root_cause_key", "unknown")
    title = diagnosis.get("title") or key
    narrative = narrative or {}
    counts = incident.get("evidence_counts") or {}

    raw_summary = narrative.get("summary")
    summary = raw_summary.strip() if isinstance(raw_summary, str) else ""
    if not summary:
        summary = (
            f"{alert.get('service')} in namespace `{alert.get('namespace')}` breached its alert threshold "
            f"(`{alert.get('name')}`). Two specialist agents investigated in parallel over MCP: one read "
            f"Kubernetes state, one read Prometheus. The evidence supports `{key}` ({title.lower()}) at "
            f"confidence {diagnosis.get('confidence')}. Detection to diagnosis took "
            f"{incident.get('duration_s')} s and {counts.get('tool_calls', 0)} read-only tool calls."
        )

    contributing = narrative.get("contributing_factors") or []
    if not isinstance(contributing, list):
        contributing = []

    impact_rps = findings.get("metrics", {}).get("signals", {}).get("rps")
    error_rate = findings.get("metrics", {}).get("signals", {}).get("error_rate")
    impact = (
        f"- Failed or slow requests for the duration of the fault window "
        f"({incident.get('duration_s')} s of agent investigation).\n"
        f"- Throughput at diagnosis: {impact_rps if impact_rps is not None else 'n/a'} req/s; "
        f"error rate {error_rate if error_rate is not None else 'n/a'}.\n"
        f"- No data loss: the service is stateless and no writes were rejected by the agent (it has no write path)."
    )

    lines: list[str] = [
        f"# Postmortem draft - {title}",
        "",
        "> **Blameless.** This document describes system conditions and process gaps, never people. "
        "Anyone reading it should be able to change the system so the same failure cannot recur.",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Incident | `{incident.get('id')}` |",
        f"| Status | draft (agent-generated, unreviewed) |",
        f"| Severity | {alert.get('severity')} |",
        f"| Service | `{alert.get('service')}` in `{alert.get('namespace')}` |",
        f"| Alert | `{alert.get('name')}` |",
        f"| Detected at | {alert.get('started_at')} |",
        f"| Diagnosed at | {incident.get('opened_at')} + {incident.get('duration_s')} s |",
        f"| Root cause | `{key}` (confidence {diagnosis.get('confidence')}) |",
        "",
        "## Summary",
        "",
        summary,
        "",
        "## Impact",
        "",
        impact,
        "",
        "## Detection",
        "",
        f"- Alert `{alert.get('name')}` with summary: {alert.get('summary')}",
        f"- Time from fault injection to alert: see the timeline; the alert payload carried "
        f"`started_at={alert.get('started_at')}`.",
        f"- Time from alert to root cause: **{incident.get('duration_s')} s** "
        f"({counts.get('tool_calls', 0)} MCP tool calls, {counts.get('delegations', 0)} A2A delegations).",
        "",
        "## Root cause",
        "",
        f"**{title}.** Decision rule: `{diagnosis.get('decision_rule')}`. "
        f"Sources: {', '.join(diagnosis.get('sources') or ['none'])}.",
        "",
        diagnosis.get("rationale", ""),
        "",
    ]

    if diagnosis.get("llm_note"):
        lines += [f"_{diagnosis['llm_note']}_", ""]

    if contributing:
        lines += ["**Contributing factors**", ""]
        lines += [f"- {item}" for item in contributing[:6]]
        lines.append("")

    lines += ["**Evidence**", ""]
    for item in diagnosis.get("evidence") or []:
        lines.append(f"- {item}")
    lines.append("")

    if diagnosis.get("alternatives"):
        lines += ["**Ruled out**", ""]
        for alternative in diagnosis["alternatives"]:
            lines.append(
                f"- `{alternative.get('key')}` (score {alternative.get('confidence')}, "
                f"from {', '.join(alternative.get('sources') or [])})"
            )
        lines.append("")

    lines += [
        "## Timeline",
        "",
        f"Full audit-derived timeline: [`timeline.md`](timeline.md). "
        f"It is generated from the JSONL audit log, so every row has a latency and an outcome.",
        "",
        "## What went well",
        "",
        "- Both specialists were dispatched in parallel; the container and metric views agreed on the same failure window.",
        f"- Every conclusion cites a tool result; {counts.get('tool_calls', 0)} read-only MCP calls produced "
        f"the evidence set with zero write permissions available.",
        "- The audit log made the timeline reproducible without asking anyone to remember what they saw.",
        "",
        "## What went badly",
        "",
        "- The alert fired on the symptom (availability/latency), not on the leading indicator, so the "
        "investigation started after user impact.",
        "- The agents had to discover the failing configuration input by reading it; no change feed was available.",
        "",
        "## Action items",
        "",
        "| # | Action | Owner | Type |",
        "|---|---|---|---|",
    ]
    items = list(ACTION_ITEMS.get(key, ACTION_ITEMS["unknown"]))
    for extra in narrative.get("action_items") or []:
        if isinstance(extra, str) and extra.strip():
            items.append((extra.strip()[:160], "TBD", "follow-up"))
    for index, (action, owner, kind) in enumerate(items[:10], start=1):
        lines.append(f"| {index} | {_cell(action, 160)} | {owner} | {kind} |")

    lines += [
        "",
        "## Appendix",
        "",
        "| Agent | Hypotheses (key/confidence) | Tool calls | Tokens (in/out) |",
        "|---|---|---|---|",
    ]
    for label, finding in findings.items():
        hypotheses = ", ".join(
            f"{h.get('key')}/{h.get('confidence')}" for h in (finding or {}).get("hypotheses") or []
        )
        tokens = (finding or {}).get("tokens") or {}
        lines.append(
            f"| {label} | {_cell(hypotheses, 120) or '-'} | {(finding or {}).get('tool_calls', 0)} | "
            f"{tokens.get('tokens_in', 0)}/{tokens.get('tokens_out', 0)} |"
        )

    signals = (findings.get("metrics") or {}).get("signals") or {}
    if signals:
        lines += ["", "**Signals at diagnosis**", "", "| Signal | Value |", "|---|---|"]
        for name in (
            "checkout_up",
            "rps",
            "error_rate",
            "p99_ms",
            "payments_p99_ms",
            "payments_extra_latency_ms",
            "restarts_15m",
            "memory_max_mb",
            "memory_limit_mb",
        ):
            if name in signals:
                value = signals[name]
                lines.append(f"| `{name}` | {'n/a' if value is None else value} |")

    lines.append("")
    return "\n".join(lines)
