"""Append-only JSONL audit log.

Every delegation, tool call and LLM call lands here with latency and token
counts, so the incident timeline and the cost numbers are derived from the same
record stream instead of being reconstructed after the fact.
"""
from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PATH = ROOT / "out" / "audit.jsonl"
_LOCK = threading.Lock()


def audit_path() -> Path:
    configured = Path(os.getenv("AUDIT_LOG", str(DEFAULT_PATH)))
    path = configured if configured.is_absolute() else ROOT / configured
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


class Audit:
    """One instance per request/task; writes are serialised in-process."""

    def __init__(self, incident_id: str = "-", path: Path | None = None):
        self.incident_id = incident_id
        self.path = path or audit_path()

    def log(self, event: str, **fields) -> dict:
        record = {
            "ts": round(time.time(), 3),
            "ts_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "event": event,
            "incident_id": self.incident_id,
            "pid": os.getpid(),
        }
        record.update(fields)
        line = json.dumps(record, default=str, separators=(",", ":"))
        with _LOCK:
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        return record

    @contextmanager
    def span(self, event: str, **fields):
        """Log one event with latency_ms and ok/error filled in on exit."""
        started = time.perf_counter()
        extra: dict = {}
        error: str | None = None
        try:
            yield extra
        except Exception as exc:  # re-raised: audit never swallows failures
            error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            merged = {k: v for k, v in {**fields, **extra}.items() if k not in ("ok", "error", "latency_ms")}
            self.log(
                event,
                latency_ms=round((time.perf_counter() - started) * 1000, 1),
                ok=error is None,
                error=error,
                **merged,
            )


def read_records(path: Path | None = None, incident_id: str | None = None) -> list[dict]:
    """Read back the log (used to build the timeline from real records)."""
    target = path or audit_path()
    if not target.exists():
        return []
    records: list[dict] = []
    with open(target, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if incident_id and record.get("incident_id") != incident_id:
                continue
            records.append(record)
    records.sort(key=lambda r: r.get("ts", 0))
    return records
