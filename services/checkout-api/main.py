"""checkout-api: the service we diagnose.

Two failure modes are baked in on purpose, both driven by configuration:

  * CHECKOUT_DB_URL is parsed at startup. A malformed value exits with code 2,
    which is what a bad config rollout looks like in production.
  * CHECKOUT_WORKER_MEMORY_MB > 0 makes the process touch that much anonymous
    memory, so the container limit turns it into an OOMKill.

The slow-dependency fault lives in payments-api (hot-reloaded config), not here.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from prometheus_client import Counter, Gauge, Histogram, make_asgi_app

SERVICE = "checkout-api"
DB_URL = os.getenv("CHECKOUT_DB_URL", "")
PAYMENTS_URL = os.getenv("PAYMENTS_URL", "http://payments-api:8000")
WORKER_MEMORY_MB = int(os.getenv("CHECKOUT_WORKER_MEMORY_MB", "0") or 0)
PORT = int(os.getenv("PORT", "8000"))

REQUESTS = Counter("checkout_requests_total", "Checkout requests by outcome", ["status"])
LATENCY = Histogram(
    "checkout_request_duration_seconds",
    "Checkout latency split by pipeline step",
    ["step"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 3.0, 5.0, 10.0),
)
DEPENDENCY_UP = Gauge("checkout_dependency_up", "1 when payments-api answered the last call")
CONFIG_VALID = Gauge("checkout_config_valid", "1 when startup configuration was accepted")

logging.basicConfig(level=logging.INFO, format='{"level":"%(levelname)s","msg":"%(message)s"}')
log = logging.getLogger(SERVICE)


def config_problems() -> list[str]:
    """Everything a bad config rollout would trip over."""
    problems: list[str] = []
    parsed = urlparse(DB_URL)
    if parsed.scheme not in ("postgres", "postgresql"):
        problems.append(f"CHECKOUT_DB_URL scheme {parsed.scheme!r} is not postgres/postgresql")
    if not parsed.hostname:
        problems.append("CHECKOUT_DB_URL has no host")
    if not parsed.path or parsed.path == "/":
        problems.append("CHECKOUT_DB_URL has no database name")
    return problems


def bloat(megabytes: int) -> None:
    """Touch real pages so the kubelet sees RSS, not just virtual size."""
    log.info("worker memory bloat enabled: %s MiB", megabytes)
    chunks: list[bytearray] = []
    for _ in range(megabytes):
        block = bytearray(1024 * 1024)
        for offset in range(0, len(block), 4096):
            block[offset] = 1
        chunks.append(block)
        time.sleep(0.02)


def build_app() -> FastAPI:
    app = FastAPI(title=SERVICE)
    app.mount("/metrics", make_asgi_app())

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.get("/readyz")
    async def readyz():
        problems = config_problems()
        if problems:
            return JSONResponse({"ready": False, "problems": problems}, status_code=503)
        return {"ready": True}

    @app.post("/checkout")
    async def checkout():
        started = time.perf_counter()
        status = "ok"
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                pay_started = time.perf_counter()
                response = await client.post(f"{PAYMENTS_URL}/charge", json={"amount": 42})
                LATENCY.labels(step="payments").observe(time.perf_counter() - pay_started)
                response.raise_for_status()
            DEPENDENCY_UP.set(1)
        except Exception as exc:  # dependency down, timeout, 5xx
            status = "error"
            DEPENDENCY_UP.set(0)
            log.warning("payments call failed: %s", exc)
        finally:
            LATENCY.labels(step="total").observe(time.perf_counter() - started)
            REQUESTS.labels(status=status).inc()
        if status == "error":
            return JSONResponse({"status": "error"}, status_code=502)
        return {"status": "ok"}

    return app


def main() -> None:
    problems = config_problems()
    if problems:
        for problem in problems:
            log.error("ConfigError: %s", problem)
        log.error("startup aborted, refusing to serve with an invalid CHECKOUT_DB_URL")
        sys.exit(2)

    CONFIG_VALID.set(1)
    if WORKER_MEMORY_MB > 0:
        threading.Thread(target=bloat, args=(WORKER_MEMORY_MB,), daemon=True).start()

    log.info("listening on :%s payments=%s", PORT, PAYMENTS_URL)
    import uvicorn

    uvicorn.run(build_app(), host="0.0.0.0", port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
