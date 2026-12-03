"""payments-api: the slow-dependency fault lives here.

extra_latency_ms is re-read from a mounted ConfigMap file on every request, so
the fault can be injected without a restart. That matters: the resulting
incident has *no* restart evidence at all, only latency, which is what makes it
a genuinely different diagnosis path from a crash loop.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path

from fastapi import FastAPI
from prometheus_client import Counter, Gauge, Histogram, make_asgi_app

SERVICE = "payments-api"
CONFIG_PATH = Path(os.getenv("PAYMENTS_CONFIG_PATH", "/etc/payments/config.json"))
PORT = int(os.getenv("PORT", "8000"))

CHARGES = Counter("payments_charges_total", "Charges processed", ["status"])
LATENCY = Histogram(
    "payments_charge_duration_seconds",
    "Charge handler latency",
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 3.0, 5.0, 10.0),
)
CONFIGURED_LATENCY = Gauge(
    "payments_config_extra_latency_ms", "Injected extra latency currently configured"
)

logging.basicConfig(level=logging.INFO, format='{"level":"%(levelname)s","msg":"%(message)s"}')
log = logging.getLogger(SERVICE)

_cached_mtime: float | None = None
_cached_latency_ms: int = 0


def extra_latency_ms() -> int:
    """Hot reload: the ConfigMap mount updates in place, no restart required."""
    global _cached_mtime, _cached_latency_ms
    try:
        mtime = CONFIG_PATH.stat().st_mtime
    except FileNotFoundError:
        return 0
    if mtime != _cached_mtime:
        try:
            payload = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            _cached_latency_ms = int(payload.get("extra_latency_ms", 0))
            _cached_mtime = mtime
            CONFIGURED_LATENCY.set(_cached_latency_ms)
            log.info("config reloaded: extra_latency_ms=%s", _cached_latency_ms)
        except Exception as exc:
            log.warning("config reload failed, keeping previous value: %s", exc)
    return _cached_latency_ms


app = FastAPI(title=SERVICE)
app.mount("/metrics", make_asgi_app())


@app.get("/healthz")
async def healthz():
    return {"ok": True, "extra_latency_ms": extra_latency_ms()}


@app.post("/charge")
async def charge():
    delay_ms = extra_latency_ms()
    started = time.perf_counter()
    if delay_ms:
        await asyncio.sleep(delay_ms / 1000.0)
    LATENCY.observe(time.perf_counter() - started)
    CHARGES.labels(status="ok").inc()
    return {"status": "ok", "delay_ms": delay_ms}


if __name__ == "__main__":
    import uvicorn

    log.info("listening on :%s config=%s", PORT, CONFIG_PATH)
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning")
