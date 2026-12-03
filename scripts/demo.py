#!/usr/bin/env python
"""`make demo`: one injected fault, one incident, verified end to end.

Exit code is the result: 0 only if the root cause matched the injected fault,
the postmortem carries the required evidence, the timeline exists and the tool
budget was met.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mesh import faults, harness  # noqa: E402


def block(title: str) -> None:
    print(f"\n{title}")
    print("-" * len(title))


def wrap(text: str, indent: str = "    ", width: int = 100) -> str:
    return textwrap.fill(text, width=width, initial_indent=indent, subsequent_indent=indent)


async def run(args: argparse.Namespace) -> int:
    scenario = harness.scenario_by_id(args.scenario)
    print(f"==> scenario `{scenario['id']}`: {scenario['title']}")

    block("preflight: A2A discovery")
    for card in await harness.check_agents_up():
        skills = ", ".join(skill["id"] for skill in card.get("skills") or [])
        print(f"    {card['name']:<24} {card['url']:<26} skills={skills}")

    if not args.keep_fault:
        print("\n==> resetting cluster to a healthy baseline")
        baseline = faults.wait_healthy(timeout=args.timeout)
        rps = baseline.get("rps") or 0.0
        p99 = baseline.get("p99_ms")
        print(
            f"    pods ready={len(baseline['pods'])} rps={rps:.2f} "
            f"p99={p99 if p99 is not None else 'n/a'} ms"
        )

    injection = faults.inject(scenario["fault"]["kind"])
    print(f"\n==> injected `{injection['kind']}` at {injection['injected_at']}")
    print(f"    {injection['detail']}")

    symptom = faults.wait_for_symptom(scenario["fault"]["kind"], timeout=args.timeout)
    print(f"\n==> symptom visible: {symptom['symptom']}")
    print(f"    {symptom['observed']}")

    alert = harness.build_alert(scenario, injection)
    print(f"\n==> alert -> commander: {alert['name']} ({alert['severity']})")
    finding = await harness.run_incident(alert)

    block("incident report")
    print(f"    id           {finding['incident_id']}")
    print(f"    root cause   {finding['root_cause_key']} - {finding['title']}")
    print(f"    confidence   {finding['confidence']} (rule: {finding['decision_rule']})")
    print(f"    duration     {finding['duration_s']} s")
    print(f"    specialists  {finding['specialist_hypotheses']}")
    print(
        "    llm          "
        + ("enabled (reviewed the rule output)" if finding.get("llm_enabled") else "disabled (deterministic rules)")
    )

    block("why")
    print(wrap(finding["rationale"]))

    block("evidence")
    for item in finding["evidence"]:
        print(wrap(f"- {item}", indent="      "))

    block("documents")
    print(f"    {finding['timeline_path']}")
    print(f"    {finding['postmortem_path']}")

    stats = harness.tool_stats(finding["incident_id"])
    block("audit-derived metrics")
    print(f"    audit records          {stats['audit_records']}")
    print(f"    tool calls             {stats['tool_calls']} across {stats['distinct_tools']} distinct tools")
    print(f"    mean tool latency      {stats['mean_tool_latency_ms']} ms (p95 {stats['p95_tool_latency_ms']} ms)")
    print(f"    llm calls              {stats['llm_calls']}")
    print(f"    diagnosis wall time    {finding['duration_s']} s")
    print(f"    tokens (in/out)        {finding['stats']['tokens_in']}/{finding['stats']['tokens_out']}")

    result = harness.score(scenario, finding)
    checks = [
        ("root cause", result["root_cause_ok"], f"expected `{result['expected']}`, got `{result['actual']}`"),
        (
            "evidence terms",
            result["terms_ok"],
            "missing " + ", ".join(result["missing_terms"])
            if result["missing_terms"]
            else f"{result['required_terms']}/{result['required_terms']} present in the postmortem",
        ),
        ("tool budget", result["evidence_ok"], f"{result['tool_calls']} calls >= {result['min_tool_calls']}"),
        ("timeline", result["timeline_ok"], result["timeline_path"]),
        ("postmortem", result["postmortem_chars"] > 1500, f"{result['postmortem_chars']} chars"),
    ]

    block("assertions")
    failed = []
    for name, ok, detail in checks:
        print(f"    [{'PASS' if ok else 'FAIL'}] {name:<15} {detail}")
        if not ok:
            failed.append(name)

    if not args.keep_fault:
        print("\n==> restoring the baseline")
        faults.reset()

    if failed:
        print(f"\nDEMO FAILED: {', '.join(failed)}")
        return 1
    print("\nDEMO PASSED: the injected fault was diagnosed and documented end to end.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="end-to-end demo of the incident-commander mesh")
    parser.add_argument(
        "--scenario",
        default="oom-kill",
        choices=["bad-config", "oom-kill", "slow-dependency"],
        help="which fault to inject (default: oom-kill, the fastest to observe)",
    )
    parser.add_argument("--timeout", type=int, default=240)
    parser.add_argument("--keep-fault", action="store_true", help="leave the cluster in the faulted state")
    args = parser.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
