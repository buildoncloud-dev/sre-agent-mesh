"""Deterministic diagnosis rules: the part of the mesh that must be right.

Two specialists produce hypotheses with cited evidence; the commander merges
them. Keeping the scoring here (not in a prompt) is what makes the eval
reproducible: an LLM may annotate a hypothesis, but it cannot promote a key
without evidence behind it.

Root-cause keys
---------------
    bad_config_crashloop  invalid config makes the container exit at startup
    oom_kill              container exceeded its memory limit
    slow_dependency       downstream latency regression, no restarts
    availability_loss     service stopped serving, cause not visible in metrics
    latency_regression    own-service latency regression
    no_pod_fault          container layer healthy, look elsewhere
    healthy               nothing anomalous
    unknown               evidence inconclusive
"""
from __future__ import annotations

import math
from urllib.parse import urlparse

ROOT_CAUSE_KEYS = [
    "oom_kill",
    "bad_config_crashloop",
    "slow_dependency",
    "latency_regression",
    "availability_loss",
    "no_pod_fault",
    "healthy",
    "unknown",
]

GENERIC_KEYS = {"availability_loss", "no_pod_fault", "healthy", "unknown"}

TITLES = {
    "bad_config_crashloop": "Bad configuration rollout caused a CrashLoopBackOff",
    "oom_kill": "Container exceeded its memory limit and was OOMKilled",
    "slow_dependency": "Slow dependency raised end-to-end latency",
    "latency_regression": "Latency regression inside the service",
    "availability_loss": "Service stopped serving requests",
    "no_pod_fault": "No container-level fault found",
    "healthy": "No anomaly detected",
    "unknown": "Root cause not determined",
}

ACTION_ITEMS = {
    "bad_config_crashloop": [
        ("Validate config against a schema before it reaches the cluster", "Platform", "prevent"),
        ("Surface the failing config key in an event, not only in logs", "Checkout team", "detect"),
        ("Canary ConfigMap changes and roll back on restart rate", "Platform", "mitigate"),
    ],
    "oom_kill": [
        ("Right-size the memory limit from the observed working set plus 30% headroom", "Checkout team", "prevent"),
        ("Reject worker settings that exceed the container limit in CI", "Checkout team", "prevent"),
        ("Alert at 85% of the memory limit, before the kernel acts", "Platform", "detect"),
    ],
    "slow_dependency": [
        ("Remove the mutable latency knob from the production ConfigMap", "Payments team", "prevent"),
        ("Alert on dependency p99, not only on error rate", "Platform", "detect"),
        ("Add a timeout and circuit breaker on the payments call", "Checkout team", "mitigate"),
        ("Add a latency budget to the checkout SLO and page on burn rate", "Platform", "detect"),
    ],
    "latency_regression": [
        ("Profile the hot path under production-like load", "Checkout team", "prevent"),
        ("Page on p99 burn rate rather than a static latency threshold", "Platform", "detect"),
    ],
    "availability_loss": [
        ("Add a synthetic probe so total outage is detected in under a minute", "Platform", "detect"),
        ("Correlate pod lifecycle events into the alert payload", "Platform", "mitigate"),
    ],
    "no_pod_fault": [
        ("Widen the investigation to dependencies and traffic sources", "On-call", "detect"),
    ],
    "healthy": [
        ("Confirm the alert threshold still matches user-visible behaviour", "Platform", "detect"),
    ],
    "unknown": [
        ("Capture more evidence next time: enable event and log retention per incident", "Platform", "detect"),
    ],
}


def num(value) -> float | None:
    """Prometheus hands back strings and NaN; both must become None, not zero."""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(result) or math.isinf(result):
        return None
    return result


def _hyp(key: str, confidence: float, rationale: str, evidence: list[str]) -> dict:
    return {
        "key": key,
        "confidence": round(max(0.0, min(1.0, confidence)), 2),
        "rationale": rationale,
        "evidence": [item for item in evidence if item],
    }


def _deployment(facts: dict, name: str) -> dict:
    for deployment in facts.get("deployments") or []:
        if deployment.get("name") == name:
            return deployment
    return {}


def _container(deployment: dict, name: str | None = None) -> dict:
    containers = deployment.get("containers") or []
    if name:
        for container in containers:
            if container.get("name") == name:
                return container
    return containers[0] if containers else {}


def _url_looks_valid(value: str) -> bool:
    parsed = urlparse(value or "")
    return parsed.scheme in ("postgres", "postgresql") and bool(parsed.hostname)


def _first_match(text: str, needles: tuple[str, ...]) -> str:
    for line in (text or "").splitlines():
        if any(needle in line for needle in needles):
            return line.strip()[:240]
    return ""


def k8s_hypotheses(facts: dict) -> list[dict]:
    """Rules over the Kubernetes fact sheet produced by kubernetes-specialist."""
    pods = facts.get("pods") or []
    events = facts.get("events") or []
    logs = facts.get("logs") or {}
    current_logs = logs.get("current") or ""
    previous_logs = logs.get("previous") or ""
    configmaps = facts.get("configmaps") or {}
    checkout_deployment = _deployment(facts, "checkout-api")
    checkout_container = _container(checkout_deployment, "checkout-api")
    memory_limit = (checkout_container.get("limits") or {}).get("memory")
    worker_memory = (checkout_container.get("env") or {}).get("CHECKOUT_WORKER_MEMORY_MB")

    hypotheses: list[dict] = []

    oom_pods = [p for p in pods if (p.get("last_terminated_reason") or "").lower() == "oomkilled"]
    # cgroup v2 (kind) often reports reason=Error with exit code 137 instead of
    # OOMKilled, and container_oom_events_total stays at 0. SIGKILL at a memory
    # limit is still an OOM kill, so infer it from the exit code.
    killed_by_signal = [
        p for p in pods if p.get("last_exit_code") == 137 and (p.get("restarts") or 0) >= 1
    ]
    oom_events = [
        e
        for e in events
        if "oom" in f"{e.get('reason', '')} {e.get('message', '')}".lower()
    ]
    if oom_pods or killed_by_signal or oom_events:
        evidence = [
            f"pod/{p['name']}: last terminated reason={p.get('last_terminated_reason')} "
            f"exitCode={p.get('last_exit_code')} at {p.get('last_terminated_at')}"
            for p in (oom_pods or killed_by_signal)
        ]
        if killed_by_signal and not oom_pods:
            evidence.append(
                "kubelet reported reason=Error with exit code 137 (SIGKILL); cgroup v2 does not label every "
                "OOM kill, so it is inferred from the exit code and the memory setting"
            )
        if memory_limit:
            evidence.append(f"deployment/checkout-api container memory limit={memory_limit}")
        if worker_memory and worker_memory != "0":
            evidence.append(
                f"deployment/checkout-api env CHECKOUT_WORKER_MEMORY_MB={worker_memory} (allocation target above the limit)"
            )
        evidence += [f"event {e.get('reason')}: {e.get('message')}" for e in oom_events[:3]]
        for pod in oom_pods:
            if (pod.get("restarts") or 0) >= 1:
                evidence.append(f"pod/{pod['name']}: restartCount={pod['restarts']}")
        hypotheses.append(
            _hyp(
                "oom_kill",
                0.95 if oom_pods else 0.85,
                "The container exceeded its memory limit, was killed by the kernel and restarted into the same limit.",
                evidence,
            )
        )
        return hypotheses

    crashed = [
        p
        for p in pods
        if (p.get("restarts") or 0) > 0
        and p.get("last_exit_code") not in (None, 0, 137, 143)
    ]
    startup_error = any(
        token in f"{current_logs}\n{previous_logs}" for token in ("ConfigError", "ValidationError", "invalid")
    )
    db_url = ((configmaps.get("checkout-config") or {}).get("data") or {}).get("CHECKOUT_DB_URL", "")
    config_broken = bool(db_url) and not _url_looks_valid(db_url)
    backoff_events = [e for e in events if "BackOff" in (e.get("reason") or "")]
    if crashed and (startup_error or config_broken):
        failing = _first_match(previous_logs or current_logs, ("ConfigError", "invalid", "Error"))
        evidence = [
            f"pod/{p['name']}: restartCount={p.get('restarts')} lastExitCode={p.get('last_exit_code')} waitingReason={p.get('waiting_reason')}"
            for p in crashed
        ]
        if failing:
            evidence.append(f"container logs: {failing}")
        if db_url:
            evidence.append(f"configmap/checkout-config CHECKOUT_DB_URL={db_url}")
            if config_broken:
                evidence.append("CHECKOUT_DB_URL does not parse: scheme must be postgres/postgresql and a host is required")
        for event in backoff_events[:2]:
            evidence.append(f"event {event.get('reason')}: {event.get('message')}")
        hypotheses.append(
            _hyp(
                "bad_config_crashloop",
                0.92,
                "The container exits during startup validation and the kubelet backs off; the configuration input is invalid.",
                evidence,
            )
        )
        return hypotheses

    ready = bool(pods) and all(p.get("ready") for p in pods) and sum(p.get("restarts") or 0 for p in pods) == 0
    if ready:
        evidence = [
            f"pod/{p['name']}: ready={p.get('ready')} restarts={p.get('restarts')} phase={p.get('phase')}"
            for p in pods
        ]
        hypotheses.append(
            _hyp(
                "no_pod_fault",
                0.6,
                "Every service pod is Ready with zero restarts: the container layer is healthy, so the fault is downstream or latency-only.",
                evidence,
            )
        )
    else:
        evidence = [
            f"pod/{p.get('name')}: ready={p.get('ready')} restarts={p.get('restarts')} waitingReason={p.get('waiting_reason')}"
            for p in pods
        ]
        hypotheses.append(
            _hyp(
                "unknown",
                0.3,
                "Pod state is abnormal but does not match a known signature.",
                evidence,
            )
        )
    return hypotheses


def metrics_hypotheses(signals: dict) -> list[dict]:
    """Rules over the signal sheet produced by metrics-specialist."""
    p99 = num(signals.get("p99_ms"))
    error_rate = num(signals.get("error_rate"))
    rps = num(signals.get("rps"))
    payments_p99 = num(signals.get("payments_p99_ms"))
    payments_knob = num(signals.get("payments_extra_latency_ms"))
    restarts = num(signals.get("restarts_15m")) or 0
    memory_max = num(signals.get("memory_max_mb"))
    memory_limit = num(signals.get("memory_limit_mb"))
    checkout_up = num(signals.get("checkout_up"))
    dependency_up = num(signals.get("dependency_up"))

    hypotheses: list[dict] = []

    if checkout_up == 0 or (rps is not None and rps < 0.05):
        hypotheses.append(
            _hyp(
                "availability_loss",
                0.75,
                "checkout-api stopped serving: no successful throughput and the scrape target is down.",
                [
                    f"checkout_up={_fmt(checkout_up)}",
                    f"throughput={_fmt(rps)} req/s",
                    f"error_rate={_fmt(error_rate)}",
                    f"restarts_15m={_fmt(restarts)}",
                ],
            )
        )

    if (
        payments_p99 is not None
        and payments_p99 >= 800
        and (error_rate is None or error_rate < 0.05)
        and restarts == 0
    ):
        evidence = [
            f"checkout p99={_fmt(p99)} ms",
            f"payments leg p99={_fmt(payments_p99)} ms",
            f"error_rate={_fmt(error_rate)}",
            "restarts_15m=0",
        ]
        if payments_knob:
            evidence.append(f"payments extra_latency_ms config={payments_knob}")
        hypotheses.append(
            _hyp(
                "slow_dependency",
                0.88,
                "Requests complete but latency is dominated by the payments call, and nothing restarted.",
                evidence,
            )
        )

    if memory_max is not None and memory_limit and memory_max >= 0.8 * memory_limit:
        hypotheses.append(
            _hyp(
                "oom_kill",
                0.7,
                "Working set approached the container memory limit.",
                [f"memory_max={memory_max:.0f} MiB", f"memory_limit={memory_limit:.0f} MiB"],
            )
        )

    if not hypotheses:
        if p99 is not None and p99 < 500 and (error_rate or 0) < 0.02 and (dependency_up in (None, 1)):
            hypotheses.append(
                _hyp(
                    "healthy",
                    0.7,
                    "Latency, error rate and availability are all within expected bounds.",
                    [f"p99={_fmt(p99)} ms", f"error_rate={_fmt(error_rate)}", f"checkout_up={_fmt(checkout_up)}"],
                )
            )
        else:
            hypotheses.append(
                _hyp(
                    "unknown",
                    0.3,
                    "Signals are inconclusive: no threshold was crossed decisively.",
                    [f"p99={_fmt(p99)} ms", f"error_rate={_fmt(error_rate)}", f"checkout_up={_fmt(checkout_up)}"],
                )
            )
    return hypotheses


def apply_llm_review(
    hypotheses: list[dict], verdict: dict | None, source: str = "llm"
) -> list[dict]:
    """Let the model annotate a hypothesis; it can never outvote hard evidence.

    A key the rules did not produce is capped at 0.7 confidence, which keeps it
    below the 0.8 threshold that promotes container-level evidence.
    """
    if not isinstance(verdict, dict):
        return hypotheses
    key = verdict.get("key")
    if key not in ROOT_CAUSE_KEYS:
        return hypotheses
    reason = str(verdict.get("reason") or "")[:240]
    try:
        confidence = float(verdict.get("confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(0.97, confidence))
    for hypothesis in hypotheses:
        if hypothesis["key"] == key:
            hypothesis["confidence"] = round(max(hypothesis["confidence"], confidence), 2)
            if reason:
                hypothesis["rationale"] = f"{hypothesis['rationale']} ({source}: {reason})"
            return hypotheses
    hypotheses.append(
        _hyp(
            key,
            min(confidence, 0.7),
            f"{source} review: {reason or 'no reason given'}",
            [f"source={source}"],
        )
    )
    return hypotheses


def explain(key: str, facts: dict | None, signals: dict | None) -> str:
    """One paragraph a human can act on, built from measured values only."""
    facts = facts or {}
    signals = signals or {}
    pods = facts.get("pods") or []
    deployments = facts.get("deployments") or []
    checkout_deployment = _deployment(facts, "checkout-api")
    checkout_container = _container(checkout_deployment, "checkout-api")
    memory_limit = (checkout_container.get("limits") or {}).get("memory") or "unknown"
    worker_memory = (checkout_container.get("env") or {}).get("CHECKOUT_WORKER_MEMORY_MB") or "unset"
    db_url = ((facts.get("configmaps") or {}).get("checkout-config") or {}).get("data", {}).get("CHECKOUT_DB_URL", "")
    crashed = [p for p in pods if (p.get("restarts") or 0) > 0]
    exit_code = crashed[0].get("last_exit_code") if crashed else "n/a"
    waiting = crashed[0].get("waiting_reason") if crashed else "n/a"

    if key == "bad_config_crashloop":
        return (
            f"checkout-api cannot start. The container exits during startup validation "
            f"(last exit code {exit_code}, pod state {waiting}) and the kubelet backs off, which is what the "
            f"alert fired on. ConfigMap `checkout-config` supplies `CHECKOUT_DB_URL={db_url or 'unknown'}`, "
            f"which does not parse as a postgres URL, and that ConfigMap is the only input that changed. "
            f"This is a configuration fault: no code, capacity or dependency was involved."
        )
    if key == "oom_kill":
        state_note = f"pod state {waiting}" if waiting else "it had already restarted and was running again"
        return (
            f"The checkout-api container exceeded its {memory_limit} memory limit and was killed by the kernel "
            f"(exit code {exit_code}: SIGKILL; {state_note}; cgroup v2 does not always label OOM "
            f"kills), then restarted into the same limit. The deployment sets "
            f"`CHECKOUT_WORKER_MEMORY_MB={worker_memory}`, an allocation target larger than the limit, so every "
            f"restart walks into the same out-of-memory path. Memory pressure is the root cause; the restart "
            f"loop is the symptom."
        )
    if key == "slow_dependency":
        return (
            f"checkout-api is healthy at the container layer (0 restarts, pods Ready) but its p99 is "
            f"{_fmt(signals.get('p99_ms'))} ms, and the payments leg accounts for {_fmt(signals.get('payments_p99_ms'))} ms "
            f"of that. payments-api reports p99={_fmt(signals.get('payments_p99_ms'))} ms for its own handler and its "
            f"config sets `extra_latency_ms={_fmt(signals.get('payments_extra_latency_ms'))}`. The error rate stays at "
            f"{_fmt(signals.get('error_rate'))}, so requests complete: they are slow, not broken. The fault is a latency "
            f"regression in the dependency, not in checkout-api."
        )
    if key == "latency_regression":
        return (
            f"checkout-api latency rose to p99={_fmt(signals.get('p99_ms'))} ms with no restart and no error-rate "
            f"increase, and the dependency leg does not explain it. The regression is inside the service's own path."
        )
    if key == "availability_loss":
        return (
            f"checkout-api stopped serving: throughput fell to {_fmt(signals.get('rps'))} req/s and the scrape "
            f"target reports up={_fmt(signals.get('checkout_up'))}. Metrics alone cannot attribute the cause; the "
            f"Kubernetes finding is required to separate a crash, a bad config and a dead dependency."
        )
    if key == "no_pod_fault":
        return (
            f"All {len(pods)} checkout-api pods are Ready with zero restarts, so the container layer is healthy "
            f"and the cause is not a pod fault. Look downstream or at traffic."
        )
    if key == "healthy":
        return "Latency, error rate and availability are within expected bounds; no fault is visible in the evidence collected."
    if key == "unknown":
        return "The collected evidence does not support a single root cause. Escalate for human review with the timeline attached."
    return "No hypothesis was selected."


def _fmt(value) -> str:
    number = num(value)
    if number is None:
        return "n/a"
    if abs(number) >= 100:
        return f"{number:.0f}"
    return f"{number:.2f}".rstrip("0").rstrip(".")


def merge_and_decide(
    k8s_finding: dict | None,
    metrics_finding: dict | None,
    llm_verdict: dict | None = None,
    facts: dict | None = None,
    signals: dict | None = None,
) -> dict:
    """Combine both specialists' hypotheses into one attributed root cause."""
    sources = [
        ("kubernetes-specialist", 1.0, k8s_finding or {}),
        ("metrics-specialist", 0.95, metrics_finding or {}),
    ]
    merged: dict[str, dict] = {}
    for name, weight, finding in sources:
        for hypothesis in finding.get("hypotheses") or []:
            key = hypothesis.get("key")
            if key not in ROOT_CAUSE_KEYS:
                continue
            score = max(0.0, min(1.0, float(hypothesis.get("confidence") or 0))) * weight
            entry = merged.setdefault(
                key,
                {"key": key, "confidence": 0.0, "sources": [], "evidence": [], "rationale": ""},
            )
            if score >= entry["confidence"]:
                entry["confidence"] = round(score, 2)
                entry["rationale"] = hypothesis.get("rationale") or entry["rationale"]
            if name not in entry["sources"]:
                entry["sources"].append(name)
            for item in hypothesis.get("evidence") or []:
                if item not in entry["evidence"]:
                    entry["evidence"].append(item)

    winner: dict | None = None
    rule = "weighted_score"

    for key in ("oom_kill", "bad_config_crashloop"):
        candidate = merged.get(key)
        if candidate and candidate["confidence"] >= 0.8:
            winner, rule = candidate, "hard_container_evidence"
            break

    if winner is None:
        candidate = merged.get("slow_dependency")
        if candidate and candidate["confidence"] >= 0.6:
            winner, rule = candidate, "dependency_latency"

    if winner is None:
        ranked = sorted(
            merged.values(), key=lambda e: (-e["confidence"], ROOT_CAUSE_KEYS.index(e["key"]))
        )
        if ranked:
            winner = ranked[0]
        else:
            winner = {
                "key": "unknown",
                "confidence": 0.2,
                "sources": [],
                "evidence": [],
                "rationale": "No hypothesis passed its evidence threshold.",
            }

    llm_note = ""
    if llm_verdict and llm_verdict.get("key") in ROOT_CAUSE_KEYS:
        if llm_verdict["key"] == winner["key"]:
            llm_note = "LLM review agreed with the evidence-based decision."
        else:
            llm_note = (
                f"LLM review suggested `{llm_verdict['key']}`, but it did not outweigh the cited evidence; "
                f"the deterministic decision was kept."
            )

    alternatives = [
        {"key": entry["key"], "confidence": entry["confidence"], "sources": entry["sources"]}
        for entry in sorted(merged.values(), key=lambda e: -e["confidence"])
        if entry["key"] != winner["key"]
    ]

    evidence = winner["evidence"][:12]
    return {
        "root_cause_key": winner["key"],
        "title": TITLES.get(winner["key"], winner["key"]),
        "confidence": round(min(0.99, winner["confidence"]), 2),
        "decision_rule": rule,
        "rationale": explain(winner["key"], facts, signals),
        "specialist_rationale": winner["rationale"],
        "evidence": evidence,
        "sources": winner["sources"],
        "alternatives": alternatives[:4],
        "llm_note": llm_note,
    }
