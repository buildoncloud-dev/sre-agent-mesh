"""k8s-readonly MCP server.

Exposes exactly four read paths an on-call engineer would use: pods, describe,
events, logs -- plus deployments and configmaps, because "what changed" is the
question that actually resolves incidents. Transport is MCP streamable HTTP on
127.0.0.1:9101 (path /mcp); every call goes through the read-only guard in
common.py.
"""
from __future__ import annotations

import json
import logging
import os

from mcp.server.fastmcp import FastMCP

from .common import (
    ToolError,
    _check_namespace,
    dump,
    kubectl,
    kubectl_json,
    mask,
    mask_env,
)

logging.basicConfig(level=logging.INFO, format='{"level":"%(levelname)s","server":"k8s-readonly","msg":"%(message)s"}')
log = logging.getLogger("k8s-readonly")

mcp = FastMCP("k8s-readonly")
mcp.settings.host = os.getenv("MCP_HOST", "127.0.0.1")
mcp.settings.port = int(os.getenv("MCP_PORT", "9101"))

DEFAULT_NS = os.getenv("MCP_NAMESPACE", "shop")


def _container_statuses(pod: dict) -> list[dict]:
    return (pod.get("status") or {}).get("containerStatuses") or []


@mcp.tool()
def list_pods(namespace: str = DEFAULT_NS) -> str:
    """List pods with phase, readiness, restart count and last termination reason."""
    _check_namespace(namespace)
    data = kubectl_json(["get", "pods", "-o", "json"], namespace=namespace)
    pods = []
    for item in data.get("items", []):
        statuses = _container_statuses(item)
        last_terminated = {}
        waiting = {}
        for status in statuses:
            last = (status.get("lastState") or {}).get("terminated") or {}
            if last:
                last_terminated = last
            state = status.get("state") or {}
            if state.get("waiting"):
                waiting = state["waiting"]
        pods.append(
            {
                "name": item["metadata"]["name"],
                "phase": (item.get("status") or {}).get("phase"),
                "created_at": item["metadata"].get("creationTimestamp"),
                "ready": all(s.get("ready") for s in statuses) if statuses else False,
                "restarts": sum(int(s.get("restartCount", 0)) for s in statuses),
                "waiting_reason": waiting.get("reason"),
                "waiting_message": (waiting.get("message") or "")[:300],
                "last_terminated_reason": last_terminated.get("reason"),
                "last_exit_code": last_terminated.get("exitCode"),
                "last_terminated_at": last_terminated.get("finishedAt"),
                "image": (item["spec"].get("containers") or [{}])[0].get("image"),
            }
        )
    return dump({"namespace": namespace, "count": len(pods), "pods": pods})


@mcp.tool()
def describe_pod(pod: str, namespace: str = DEFAULT_NS) -> str:
    """kubectl describe output for one pod: conditions, limits, events, mounts."""
    _check_namespace(namespace)
    text = kubectl(["describe", "pod", pod], namespace=namespace)
    return dump({"pod": pod, "namespace": namespace, "describe": text[:6000]})


@mcp.tool()
def get_events(namespace: str = DEFAULT_NS, limit: int = 40) -> str:
    """Recent namespace events, newest last, with involved object and count."""
    _check_namespace(namespace)
    data = kubectl_json(
        ["get", "events", "--sort-by=.lastTimestamp", "-o", "json"], namespace=namespace
    )
    events = []
    for item in data.get("items", [])[-max(1, min(limit, 200)):]:
        involved = item.get("involvedObject") or {}
        events.append(
            {
                "time": item.get("lastTimestamp") or item.get("eventTime") or item.get("firstTimestamp"),
                "type": item.get("type"),
                "reason": item.get("reason"),
                "object": f"{involved.get('kind','')}/{involved.get('name','')}",
                "count": item.get("count", 1),
                "message": (item.get("message") or "")[:400],
            }
        )
    return dump({"namespace": namespace, "count": len(events), "events": events})


@mcp.tool()
def get_logs(
    pod: str,
    namespace: str = DEFAULT_NS,
    container: str = "",
    tail_lines: int = 80,
    previous: bool = False,
) -> str:
    """Container logs. previous=true returns the crashed instance's logs."""
    _check_namespace(namespace)
    args = ["logs", pod, f"--tail={max(1, min(tail_lines, 500))}"]
    if container:
        args += ["-c", container]
    if previous:
        args.append("--previous")
    try:
        text = kubectl(args, namespace=namespace)
    except ToolError as exc:
        # A missing previous instance is normal on the first crash; surface it.
        return dump({"pod": pod, "previous": previous, "error": str(exc), "lines": []})
    return dump(
        {
            "pod": pod,
            "previous": previous,
            "lines": [line for line in text.splitlines() if line.strip()][-400:],
        }
    )


@mcp.tool()
def list_deployments(namespace: str = DEFAULT_NS) -> str:
    """Deployments with replica health, image, container limits and env (masked)."""
    _check_namespace(namespace)
    data = kubectl_json(["get", "deployments", "-o", "json"], namespace=namespace)
    deployments = []
    for item in data.get("items", []):
        spec_containers = ((item.get("spec") or {}).get("template") or {}).get("spec", {}).get("containers", [])
        containers = []
        for container in spec_containers:
            resources = container.get("resources") or {}
            containers.append(
                {
                    "name": container.get("name"),
                    "image": container.get("image"),
                    "limits": (resources.get("limits") or {}),
                    "requests": (resources.get("requests") or {}),
                    "env": mask_env(container.get("env")),
                    "revision": (
                        (item.get("metadata") or {}).get("annotations", {}).get(
                            "deployment.kubernetes.io/revision"
                        )
                    ),
                }
            )
        deployments.append(
            {
                "name": item["metadata"]["name"],
                "replicas": (item.get("spec") or {}).get("replicas"),
                "ready_replicas": (item.get("status") or {}).get("readyReplicas", 0),
                "updated_replicas": (item.get("status") or {}).get("updatedReplicas", 0),
                "containers": containers,
            }
        )
    return dump({"namespace": namespace, "deployments": deployments})


@mcp.tool()
def get_configmap(name: str, namespace: str = DEFAULT_NS) -> str:
    """ConfigMap data (credential-looking values masked). Read-only by design."""
    _check_namespace(namespace)
    data = kubectl_json(["get", "configmap", name, "-o", "json"], namespace=namespace)
    raw = data.get("data") or {}
    return dump(
        {
            "namespace": namespace,
            "name": name,
            "data": {key: mask(value) for key, value in raw.items()},
            "keys": sorted(raw),
        }
    )


if __name__ == "__main__":
    log.info("starting k8s-readonly on %s:%s", mcp.settings.host, mcp.settings.port)
    mcp.run(transport="streamable-http")
