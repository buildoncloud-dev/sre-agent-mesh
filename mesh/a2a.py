"""A small, honest implementation of the A2A protocol surface this mesh needs.

Wire surface
------------
    GET  /.well-known/agent-card.json     agent card (discovery)
    POST /            {"method":"message/send"}  -> Task
    POST /            {"method":"tasks/get"}     -> Task

The transport is JSON-RPC 2.0 over HTTP; a message carries `parts` of kind
`text` and `data`, and the reply is a Task whose `artifacts` carry the findings.
Only the blocking `message/send` variant is implemented (no streaming, no push
notifications), which is why `capabilities.streaming` is false in every card.

Writing this instead of importing an SDK is deliberate: it is ~150 lines, it has
no version drift to debug on demo day, and the wire shape stays readable in the
audit log.
"""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

CARD_PATH = "/.well-known/agent-card.json"
PROTOCOL_VERSION = "0.3.0"


def new_id(prefix: str = "") -> str:
    return f"{prefix}{uuid.uuid4().hex[:16]}"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def text_part(text: str) -> dict:
    return {"kind": "text", "text": text}


def data_part(data: dict) -> dict:
    return {"kind": "data", "data": data}


def agent_card(*, name: str, description: str, url: str, skills: list[dict], version: str = "0.1.0") -> dict:
    return {
        "name": name,
        "description": description,
        "url": url,
        "version": version,
        "protocolVersion": PROTOCOL_VERSION,
        "preferredTransport": "JSONRPC",
        "capabilities": {"streaming": False, "pushNotifications": False, "stateTransitionHistory": True},
        "defaultInputModes": ["application/json", "text/plain"],
        "defaultOutputModes": ["application/json", "text/plain"],
        "skills": skills,
    }


def _status(state: str, message: str | None = None) -> dict:
    status: dict[str, Any] = {"state": state, "timestamp": now_iso()}
    if message:
        status["message"] = {
            "kind": "message",
            "role": "agent",
            "messageId": new_id("msg-"),
            "parts": [text_part(message)],
        }
    return status


def make_task(
    task_id: str,
    context_id: str,
    state: str,
    artifacts: list[dict] | None = None,
    message: str | None = None,
    history: list[dict] | None = None,
) -> dict:
    task: dict[str, Any] = {
        "kind": "task",
        "id": task_id,
        "contextId": context_id,
        "status": _status(state, message),
    }
    if artifacts:
        task["artifacts"] = artifacts
    if history:
        task["history"] = history
    return task


# (message, task_id) -> {"state", "artifacts", "message"}
Handler = Callable[[dict, str], Awaitable[dict]]


class A2AServer:
    """Serves one agent. Handlers are awaited inline, so replies are complete."""

    def __init__(self, card: dict, handler: Handler):
        self.card = card
        self.handler = handler
        self.tasks: dict[str, dict] = {}

    def app(self) -> FastAPI:
        app = FastAPI(title=self.card["name"])

        @app.get(CARD_PATH)
        async def card() -> dict:
            return self.card

        @app.get("/healthz")
        async def healthz() -> dict:
            return {"ok": True, "agent": self.card["name"], "tasks": len(self.tasks)}

        @app.post("/")
        async def rpc(request: Request) -> JSONResponse:
            try:
                body = await request.json()
            except Exception:
                return JSONResponse(
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}},
                    status_code=400,
                )
            request_id = body.get("id")
            method = body.get("method")
            params = body.get("params") or {}

            if method == "message/send":
                return JSONResponse(await self._message_send(params, request_id))
            if method == "tasks/get":
                task_id = params.get("id") or params.get("taskId")
                if task_id in self.tasks:
                    return JSONResponse({"jsonrpc": "2.0", "id": request_id, "result": self.tasks[task_id]})
                return JSONResponse(
                    {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32001, "message": "task not found"}}
                )
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": f"method not found: {method}"},
                }
            )

        return app

    async def _message_send(self, params: dict, request_id: Any) -> dict:
        message = params.get("message") or {}
        task_id = params.get("taskId") or message.get("taskId") or new_id("task-")
        context_id = params.get("contextId") or message.get("contextId") or new_id("ctx-")
        self.tasks[task_id] = make_task(task_id, context_id, "working", history=[message])
        try:
            result = await self.handler(message, task_id)
            state = result.get("state", "completed")
            task = make_task(
                task_id,
                context_id,
                state,
                artifacts=result.get("artifacts"),
                message=result.get("message"),
                history=[message],
            )
        except Exception as exc:  # a failed task is still a protocol-level success
            task = make_task(
                task_id,
                context_id,
                "failed",
                message=f"{type(exc).__name__}: {exc}",
                history=[message],
            )
        self.tasks[task_id] = task
        return {"jsonrpc": "2.0", "id": request_id, "result": task}


class A2AClient:
    """Caller side: discovery plus one blocking delegation at a time."""

    def __init__(self, base_url: str, name: str = ""):
        self.base_url = base_url.rstrip("/")
        self.name = name

    async def get_card(self, timeout: float = 15.0) -> dict:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(f"{self.base_url}{CARD_PATH}")
            response.raise_for_status()
            return response.json()

    async def send(
        self,
        text: str,
        data: dict | None = None,
        skill: str = "",
        timeout: float = 240.0,
    ) -> dict:
        parts = [text_part(text)]
        if data is not None:
            parts.append(data_part(data))
        message = {
            "kind": "message",
            "role": "user",
            "messageId": new_id("msg-"),
            "parts": parts,
            "metadata": {"skill": skill} if skill else {},
        }
        payload = {
            "jsonrpc": "2.0",
            "id": new_id("rpc-"),
            "method": "message/send",
            "params": {"message": message},
        }
        started = time.perf_counter()
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(f"{self.base_url}/", json=payload)
            response.raise_for_status()
            body = response.json()
        if "error" in body:
            raise RuntimeError(f"A2A error from {self.name or self.base_url}: {body['error']}")
        task = body["result"]
        task["_client_latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
        return task


def task_state(task: dict) -> str:
    return ((task.get("status") or {}).get("state")) or "unknown"


def task_data_parts(task: dict) -> list[dict]:
    """Flatten every data part in artifacts (and the status message)."""
    out: list[dict] = []
    for artifact in task.get("artifacts") or []:
        for part in artifact.get("parts") or []:
            if part.get("kind") == "data" and isinstance(part.get("data"), dict):
                out.append(part["data"])
    return out


def task_text(task: dict) -> str:
    chunks: list[str] = []
    for artifact in task.get("artifacts") or []:
        for part in artifact.get("parts") or []:
            if part.get("kind") == "text" and part.get("text"):
                chunks.append(part["text"])
    status_message = ((task.get("status") or {}).get("message") or {}).get("parts") or []
    for part in status_message:
        if part.get("text"):
            chunks.append(part["text"])
    return "\n".join(chunks).strip()


def message_payload(message: dict) -> dict:
    """Read the caller's data part, tolerating a JSON text part as fallback."""
    for part in message.get("parts") or []:
        if part.get("kind") == "data" and isinstance(part.get("data"), dict):
            return part["data"]
    for part in message.get("parts") or []:
        if part.get("kind") == "text" and part.get("text", "").lstrip().startswith("{"):
            import json

            try:
                return json.loads(part["text"])
            except json.JSONDecodeError:
                continue
    return {}
