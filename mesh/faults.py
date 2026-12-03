"""Fault injection and symptom waits, driven from the host with kubectl.

Three faults, three different evidence shapes:

  bad-config       malformed CHECKOUT_DB_URL -> exit code 2 -> CrashLoopBackOff
  oom-kill         CHECKOUT_WORKER_MEMORY_MB=512 against a 192Mi limit -> OOMKilled
  slow-dependency  payments-api extra_latency_ms=1800 -> latency, no restarts

`slow-dependency` deliberately causes no pod churn: if the agents just grep for
restarts they will miss it, which is the point of having a metrics specialist.
"""
from __future__ import annotations

import json
import math
import subprocess
import time
import urllib.parse
import urllib.request

from .config import CONFIG

NAMESPACE = CONFIG["namespace"]
PROMETHEUS_URL = CONFIG["prometheus_url"].rstrip("/")
SCENARIO_KINDS = ("bad-config", "oom-kill", "slow-dependency")

CHECKOUT_CONFIG = """apiVersion: v1
kind: ConfigMap
metadata:
  name: checkout-config
  namespace: {namespace}
data:
  CHECKOUT_DB_URL: "{db_url}"
  PAYMENTS_URL: "http://payments-api:8000"
"""

PAYMENTS_CONFIG = """apiVersion: v1
kind: ConfigMap
metadata:
  name: payments-config
  namespace: {namespace}
data:
  config.json: '{{"extra_latency_ms": {latency}}}'
"""


def kubectl(args: list[str], stdin: str | None = None, timeout: int = 180) -> str:
    argv = ["kubectl", "-n", NAMESPACE, *args]
    completed = subprocess.run(
        argv, input=stdin, capture_output=True, text=True, timeout=timeout, check=False
    )
    if completed.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)} failed: {(completed.stderr or '').strip()[:800]}")
    return completed.stdout


def apply(manifest: str) -> None:
    kubectl(["apply", "-f", "-"], stdin=manifest)


def set_config(db_url: str) -> None:
    apply(CHECKOUT_CONFIG.format(namespace=NAMESPACE, db_url=db_url))


def set_payments_latency(milliseconds: int) -> None:
    apply(PAYMENTS_CONFIG.format(namespace=NAMESPACE, latency=milliseconds))


def pod_snapshot() -> list[dict]:
    raw = kubectl(["get", "pods", "-o", "json"])
    payload = json.loads(raw or "{}")
    pods = []
    for item in payload.get("items", []):
        statuses = (item.get("status") or {}).get("containerStatuses") or []
        last_terminated = {}
        waiting = {}
        for status in statuses:
            terminated = (status.get("lastState") or {}).get("terminated") or {}
            if terminated:
                last_terminated = terminated
            if (status.get("state") or {}).get("waiting"):
                waiting = status["state"]["waiting"]
        pods.append(
            {
                "name": item["metadata"]["name"],
                "phase": (item.get("status") or {}).get("phase"),
                "ready": all(s.get("ready") for s in statuses) if statuses else False,
                "restarts": sum(int(s.get("restartCount", 0)) for s in statuses),
                "waiting_reason": waiting.get("reason"),
                "last_terminated_reason": last_terminated.get("reason"),
                "last_exit_code": last_terminated.get("exitCode"),
            }
        )
    return pods


def prom_value(query: str) -> float | None:
    """Harness-side Prometheus read: no MCP involved, so waits stay independent."""
    url = f"{PROMETHEUS_URL}/api/v1/query?" + urllib.parse.urlencode({"query": query})
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            body = json.loads(response.read().decode())
    except Exception:
        return None
    result = ((body.get("data") or {}).get("result")) or []
    if not result:
        return None
    try:
        value = float(result[0]["value"][1])
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    if math.isnan(value) or math.isinf(value):
        return None
    return value


P99_QUERY = (
    'histogram_quantile(0.99, sum by (le) '
    '(rate(checkout_request_duration_seconds_bucket{step="total"}[2m])))'
)
UP_QUERY = f'min(up{{namespace="{NAMESPACE}",pod=~"checkout-api.*"}})'
RPS_QUERY = "sum(rate(checkout_requests_total[2m]))"


def inject(kind: str, value: int | None = None) -> dict:
    if kind == "bad-config":
        set_config("postgresql://")
        kubectl(["rollout", "restart", "deployment/checkout-api"])
        detail = 'ConfigMap checkout-config: CHECKOUT_DB_URL -> "postgresql://" (no host), rollout restarted'
    elif kind == "oom-kill":
        megabytes = value or 512
        kubectl(["set", "env", "deployment/checkout-api", f"CHECKOUT_WORKER_MEMORY_MB={megabytes}"])
        detail = f"deployment/checkout-api: CHECKOUT_WORKER_MEMORY_MB={megabytes} against a 192Mi limit"
    elif kind == "slow-dependency":
        milliseconds = value or 1800
        set_payments_latency(milliseconds)
        detail = f"ConfigMap payments-config: extra_latency_ms={milliseconds} (hot reload, no restart)"
    else:
        raise ValueError(f"unknown fault kind {kind!r}; expected one of {SCENARIO_KINDS}")
    return {
        "kind": kind,
        "detail": detail,
        "injected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def reset() -> None:
    """Return the cluster to a known-good baseline before every scenario."""
    set_config("postgresql://shop:shop@postgres.shop.svc.cluster.local:5432/checkout")
    set_payments_latency(0)
    kubectl(["set", "env", "deployment/checkout-api", "CHECKOUT_WORKER_MEMORY_MB=0"])
    kubectl(["rollout", "restart", "deployment/checkout-api", "deployment/payments-api"])
    kubectl(["rollout", "status", "deployment/payments-api", "--timeout=180s"])
    kubectl(["rollout", "status", "deployment/checkout-api", "--timeout=180s"])


def wait_healthy(timeout: int = 240, poll: float = 4.0) -> dict:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        pods = [p for p in pod_snapshot() if p["name"].startswith(("checkout-api", "payments-api"))]
        ready = len(pods) >= 2 and all(p["ready"] for p in pods)
        up = prom_value(UP_QUERY)
        rps = prom_value(RPS_QUERY)
        p99 = prom_value(P99_QUERY)
        last = f"ready={ready} up={up} rps={rps} p99={p99}"
        if ready and up == 1 and (rps or 0) > 0.5 and (p99 is None or p99 < 1.0):
            return {"pods": pods, "rps": rps, "p99_ms": None if p99 is None else round(p99 * 1000, 1)}
        time.sleep(poll)
    raise RuntimeError(f"cluster did not reach a healthy baseline within {timeout}s ({last})")


def wait_for_symptom(kind: str, timeout: int = 240, poll: float = 4.0) -> dict:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        pods = [p for p in pod_snapshot() if p["name"].startswith("checkout-api")]
        if kind == "bad-config":
            hit = [p for p in pods if p["waiting_reason"] == "CrashLoopBackOff" or p["restarts"] >= 3]
            last = f"waiting={[p['waiting_reason'] for p in pods]} restarts={[p['restarts'] for p in pods]}"
            if hit:
                return {"symptom": "crashloopbackoff", "pods": hit, "observed": last}
        elif kind == "oom-kill":
            hit = [
                p
                for p in pods
                if (p["last_terminated_reason"] or "").lower() == "oomkilled"
                or p["last_exit_code"] == 137
            ]
            last = f"last_terminated={[p['last_terminated_reason'] for p in pods]} exit={[p['last_exit_code'] for p in pods]}"
            if hit:
                return {"symptom": "oom-killed (exit 137)", "pods": hit, "observed": last}
        elif kind == "slow-dependency":
            p99 = prom_value(P99_QUERY)
            last = f"p99={p99}"
            if p99 is not None and p99 > 0.8:
                return {"symptom": "latency", "p99_ms": round(p99 * 1000, 1), "observed": last}
        else:
            raise ValueError(f"unknown fault kind {kind!r}")
        time.sleep(poll)
    raise RuntimeError(f"symptom {kind!r} did not appear within {timeout}s ({last})")
