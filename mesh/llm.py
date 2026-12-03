"""OpenAI-compatible LLM client, entirely optional.

If LLM_BASE_URL / LLM_API_KEY / LLM_MODEL are not all set, every helper returns
None and the agents fall back to their deterministic rule engine. That is what
makes `make demo` and `make eval` runnable offline and reproducible; the LLM
path is an upgrade, not a dependency.

Where the LLM is allowed to act:
  * specialists: rank/annotate hypotheses (validated against the rule keys)
  * commander: prose for the postmortem summary (never the root cause)
"""
from __future__ import annotations

import json
import os
import time

import httpx

from .audit import Audit

SYSTEM_DEFAULT = (
    "You are an SRE assistant. Answer with a single JSON object and nothing else. "
    "Never invent evidence: only use the facts provided."
)


def enabled() -> bool:
    return all(os.getenv(key) for key in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"))


async def chat_json(
    user_prompt: str,
    *,
    audit: Audit | None = None,
    purpose: str = "",
    system: str = SYSTEM_DEFAULT,
    max_tokens: int = 700,
    timeout: float = 45.0,
    stats: dict | None = None,
) -> dict | None:
    """Return a parsed JSON object, or None on any failure (agents must cope)."""
    if not enabled():
        return None

    base = os.environ["LLM_BASE_URL"].rstrip("/")
    payload = {
        "model": os.environ["LLM_MODEL"],
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0,
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
    }
    started = time.perf_counter()
    parsed: dict | None = None
    error: str | None = None
    usage: dict = {}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{base}/chat/completions",
                json=payload,
                headers={"Authorization": f"Bearer {os.environ['LLM_API_KEY']}"},
            )
            response.raise_for_status()
            body = response.json()
        usage = body.get("usage") or {}
        content = body["choices"][0]["message"]["content"]
        parsed = json.loads(content)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"

    tokens_in = int(usage.get("prompt_tokens", 0) or 0)
    tokens_out = int(usage.get("completion_tokens", 0) or 0)
    if stats is not None:
        stats["tokens_in"] = stats.get("tokens_in", 0) + tokens_in
        stats["tokens_out"] = stats.get("tokens_out", 0) + tokens_out
    if audit is not None:
        audit.log(
            "llm_call",
            purpose=purpose,
            model=os.environ.get("LLM_MODEL"),
            latency_ms=round((time.perf_counter() - started) * 1000, 1),
            ok=error is None,
            error=error,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )
    return parsed
