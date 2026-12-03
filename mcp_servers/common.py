"""Shared plumbing for the MCP servers: a hard read-only guard, kubectl runner,
output masking and JSON helpers.

The guard is the point of this module. These servers are handed to an LLM-driven
agent, so "read-only" must be enforced by the code path, not by convention: only
an explicit allowlist of kubectl verbs can ever reach a subprocess, and the
Prometheus client can only issue GET against a fixed base URL.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess

log = logging.getLogger("mcp")

ALLOWED_KUBECTL_VERBS = {
    "get",
    "describe",
    "logs",
    "explain",
    "api-resources",
    "version",
}
# Anything mutating, interactive or pod-executing is rejected before spawn.
DENIED_ARG_TOKENS = {
    "delete",
    "apply",
    "patch",
    "replace",
    "create",
    "edit",
    "set",
    "scale",
    "rollout",
    "exec",
    "attach",
    "cp",
    "port-forward",
    "proxy",
    "run",
    "label",
    "annotate",
    "drain",
    "cordon",
    "uncordon",
    "taint",
    "auth",
}
NAMESPACE_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
ALLOWED_NAMESPACES = {
    ns.strip()
    for ns in os.getenv("ALLOWED_NAMESPACES", "shop").split(",")
    if ns.strip()
}
MAX_OUTPUT_CHARS = int(os.getenv("MCP_MAX_OUTPUT_CHARS", "20000"))


class ToolError(RuntimeError):
    """Raised for a rejected or failed read-only call."""


def _check_namespace(namespace: str) -> str:
    if not NAMESPACE_RE.match(namespace or ""):
        raise ToolError(f"invalid namespace: {namespace!r}")
    if namespace not in ALLOWED_NAMESPACES:
        raise ToolError(
            f"namespace {namespace!r} is not in the allowlist {sorted(ALLOWED_NAMESPACES)}"
        )
    return namespace


def _check_argv(argv: list[str]) -> None:
    if not argv:
        raise ToolError("empty kubectl invocation")
    verb = argv[0]
    if verb not in ALLOWED_KUBECTL_VERBS:
        raise ToolError(f"kubectl verb {verb!r} is not read-only / not allowed")
    for token in argv:
        if token in DENIED_ARG_TOKENS:
            raise ToolError(f"argument {token!r} is not allowed on a read-only server")


def kubectl(args: list[str], namespace: str | None = None, timeout: int = 30) -> str:
    """Run kubectl with an argv list (never a shell) and return stdout+stderr."""
    _check_argv(args)
    argv = ["kubectl"]
    if namespace:
        argv += ["-n", _check_namespace(namespace)]
    argv += list(args)
    log.info("kubectl %s", " ".join(args))
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ToolError("kubectl binary not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise ToolError(f"kubectl timed out after {timeout}s") from exc
    output = (completed.stdout or "") + (completed.stderr or "")
    if completed.returncode != 0:
        raise ToolError(f"kubectl exited {completed.returncode}: {output.strip()[:600]}")
    return output


def kubectl_json(args: list[str], namespace: str | None = None) -> dict:
    return json.loads(kubectl(args, namespace=namespace) or "{}")


def mask(value: str) -> str:
    """Never let a credential leave the cluster, even a fake one."""
    if not isinstance(value, str):
        return value
    return re.sub(r"(://[^:/@]+:)[^@]+(@)", r"\1***\2", value)


def mask_env(env: list[dict]) -> dict[str, str]:
    out: dict[str, str] = {}
    for entry in env or []:
        name = entry.get("name", "")
        value = entry.get("value", "")
        if re.search(r"(?i)(password|secret|token|api[-_]?key)", name):
            value = "***"
        else:
            value = mask(str(value))
        out[name] = value
    return out


def dump(payload: dict) -> str:
    """MCP tools return JSON text: one shape for every tool keeps agents simple.

    Truncation still has to produce valid JSON, otherwise the client cannot parse
    the envelope at all and the agent loses every field, not just the big one.
    """
    text = json.dumps(payload, default=str, sort_keys=True)
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return json.dumps(
        {
            "truncated": True,
            "original_chars": len(text),
            "top_level_keys": sorted(payload),
            "preview": text[:MAX_OUTPUT_CHARS],
        },
        default=str,
        sort_keys=True,
    )
