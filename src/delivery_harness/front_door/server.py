"""Concurrent HTTP & MCP JSON-RPC 2.0 Front Door server implementing Factory Contract v1."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from delivery_harness.config import HarnessSettings
from delivery_harness.front_door.auth import verify_incoming_request
from delivery_harness.models import (
    DeliverRequest,
    SubmitOrderRequest,
)
from delivery_harness.orchestrator import DeliveryOrchestrator

logger = logging.getLogger("delivery_harness.front_door.server")


MCP_TOOLS_SCHEMA = [
    {
        "name": "describe",
        "description": "Describe the delivery harness capabilities, contract version, harnesses, and models.",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "submit_order",
        "description": "Submit a new_product or change order to discover, build, verify, and deploy an application.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string"},
                "run_id": {"type": "string"},
                "kind": {"type": "string", "enum": ["new_product", "change"]},
                "product_id": {"type": "string"},
                "client_name": {"type": "string"},
                "request_text": {"type": "string"},
                "world": {"type": "object"},
                "virtual_now": {"type": "string"},
                "model_gateway": {"type": "object"},
            },
            "required": ["order_id", "run_id", "kind", "client_name", "request_text", "world", "virtual_now"],
        },
    },
    {
        "name": "order_status",
        "description": "Check discovery, build, test, and deployment status of an order.",
        "inputSchema": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}},
            "required": ["order_id"],
        },
    },
    {
        "name": "deliver",
        "description": "Deliver a live event, customer message, approval decision, or scheduled trigger to a live product.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "product_id": {"type": "string"},
                "request_id": {"type": "string"},
                "kind": {"type": "string"},
                "virtual_now": {"type": "string"},
                "payload": {"type": "object"},
            },
            "required": ["product_id", "request_id", "kind", "virtual_now", "payload"],
        },
    },
]


class FrontDoorServer:
    """Exposes Factory Contract v1 over MCP Streamable HTTP (/mcp) and REST (/tools/{name})."""

    def __init__(
        self,
        settings: Optional[HarnessSettings] = None,
        orchestrator: Optional[DeliveryOrchestrator] = None,
    ) -> None:
        self.settings = settings or HarnessSettings.from_env()
        self.settings.ensure_directories()
        self.orchestrator = orchestrator or DeliveryOrchestrator(self.settings)

        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(target=self._run_loop, daemon=True)
        self._loop_thread.start()
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._http_thread: Optional[threading.Thread] = None

        self._webhook_lock = threading.Lock()
        self._webhook_cache: OrderedDict[str, Tuple[float, int, Dict[str, Any]]] = OrderedDict()
        self._webhook_inflight: Dict[str, threading.Event] = {}

    def _active_signing_secret(self) -> str:
        if self.settings.harness_auth_secret and self.settings.harness_auth_secret != "dev-secret-change-me":
            env_harness_secret = os.getenv("HARNESS_AUTH_SECRET", "").strip()
            if self.settings.harness_auth_secret != env_harness_secret:
                return self.settings.harness_auth_secret
        env_secret = os.getenv("SIMHOURS_SIGNING_SECRET", "").strip()
        if env_secret:
            return env_secret
        env_file = Path(".env")
        if env_file.exists():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s.startswith("SIMHOURS_SIGNING_SECRET="):
                    val = s.split("=", 1)[1].strip().strip('"').strip("'")
                    if val:
                        return val
        return self.settings.harness_auth_secret

    def _get_cached_webhook(self, webhook_id: str) -> Optional[Tuple[int, Dict[str, Any]]]:
        now = time.time()
        with self._webhook_lock:
            entry = self._webhook_cache.get(webhook_id)
            if not entry:
                return None
            ts, status, body = entry
            if now - ts > 3600:
                self._webhook_cache.pop(webhook_id, None)
                return None
            self._webhook_cache.move_to_end(webhook_id)
            return status, body

    def _store_cached_webhook(self, webhook_id: str, status: int, body: Dict[str, Any]) -> None:
        with self._webhook_lock:
            self._webhook_cache[webhook_id] = (time.time(), status, body)
            self._webhook_cache.move_to_end(webhook_id)
            while len(self._webhook_cache) > 4096:
                self._webhook_cache.popitem(last=False)

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _run_coro(self, coro: Any) -> Any:
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result()

    async def dispatch_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if name == "describe":
            return self.orchestrator.describe().to_dict()
        if name == "submit_order":
            req = SubmitOrderRequest.from_dict(arguments)
            resp = await self.orchestrator.submit_order(req)
            return resp.to_dict()
        if name == "order_status":
            order_id = str(arguments["order_id"])
            return self.orchestrator.order_status(order_id).to_dict()
        if name == "deliver":
            req = DeliverRequest.from_dict(arguments)
            resp = await self.orchestrator.deliver(req)
            return resp.to_dict()
        if name == "start":
            if "world" in arguments and "request_text" in arguments:
                payload = {"kind": "new_product", **arguments}
                req = SubmitOrderRequest.from_dict(payload)
                resp = await self.orchestrator.submit_order(req)
                return resp.to_dict()
            return {"accepted": True, "status": "started", "message": "Harness session started"}
        if name == "echo":
            if "product_id" in arguments and "request_id" in arguments and "payload" in arguments:
                req = DeliverRequest.from_dict(arguments)
                resp = await self.orchestrator.deliver(req)
                return resp.to_dict()
            return {"ok": True, "echo": arguments}
        if name == "change":
            if "product_id" in arguments and "world" in arguments and "request_text" in arguments:
                payload = {"kind": "change", **arguments}
                req = SubmitOrderRequest.from_dict(payload)
                resp = await self.orchestrator.submit_order(req)
                return resp.to_dict()
            return {"accepted": True, "status": "accepted", "message": "Change request accepted"}
        raise ValueError(f"Unknown tool: {name}")

    def handle_http_request(
        self,
        *,
        method: str,
        path: str,
        headers: Dict[str, str],
        raw_body: bytes,
    ) -> Tuple[int, Dict[str, Any]]:
        clean_path = path.split("?", 1)[0]
        if clean_path in ("/healthz", "/readyz"):
            return 200, {
                "status": "ok",
                "harness": self.settings.harness_name,
                "version": self.settings.harness_version,
            }

        if clean_path == "/mcp" and method == "GET":
            return 405, {"error": "Method Not Allowed: use POST /mcp for JSON-RPC requests"}
        if clean_path == "/mcp" and method == "DELETE":
            return 200, {"closed": True}

        norm_headers = {k.lower(): v for k, v in headers.items()}
        sig_header = norm_headers.get("x-simhours-signature") or norm_headers.get("x-harness-signature")
        try:
            webhook_id = verify_incoming_request(
                secret=self._active_signing_secret(),
                authorization_header=norm_headers.get("authorization"),
                signature_header=sig_header,
                raw_body=raw_body,
                headers=norm_headers,
                require_auth=self.settings.harness_require_auth,
                require_hmac=self.settings.harness_require_hmac,
                tolerance_seconds=self.settings.harness_signature_tolerance_seconds,
            )
        except (PermissionError, ValueError) as exc:
            return 401, {"error": str(exc)}

        if webhook_id:
            cached = self._get_cached_webhook(webhook_id)
            if cached is not None:
                return cached

            with self._webhook_lock:
                cached = self._webhook_cache.get(webhook_id)
                if cached is not None:
                    return cached[1], cached[2]
                inflight = self._webhook_inflight.get(webhook_id)
                if inflight is not None:
                    is_owner = False
                else:
                    inflight = threading.Event()
                    self._webhook_inflight[webhook_id] = inflight
                    is_owner = True

            if not is_owner:
                inflight.wait(timeout=30.0)
                resolved = self._get_cached_webhook(webhook_id)
                if resolved is not None:
                    return resolved

            try:
                status, body = self._dispatch_authenticated_request(method=method, path=clean_path, raw_body=raw_body)
                if 200 <= status < 300:
                    self._store_cached_webhook(webhook_id, status, body)
                return status, body
            finally:
                with self._webhook_lock:
                    ev = self._webhook_inflight.pop(webhook_id, None)
                    if ev:
                        ev.set()

        return self._dispatch_authenticated_request(method=method, path=clean_path, raw_body=raw_body)

    def _dispatch_authenticated_request(
        self,
        *,
        method: str,
        path: str,
        raw_body: bytes,
    ) -> Tuple[int, Dict[str, Any]]:
        if path.startswith("/admin/kill/") and method == "POST":
            run_id = path[len("/admin/kill/") :]
            self.orchestrator.guardrails.trigger_kill_switch(run_id, reason="Manual operator kill switch")
            return 200, {"run_id": run_id, "killed": True}

        if path == "/admin/ledger" and method == "GET":
            return 200, self.orchestrator.ledger.summary()

        if path.startswith("/admin/mold/") and method == "GET":
            pid = path[len("/admin/mold/") :]
            mold = self.orchestrator.molds.get(pid)
            if not mold:
                return 404, {"error": f"Unknown product_id: {pid}"}
            return 200, mold.to_dict()

        if path.startswith("/tools/") and method == "POST":
            tool_name = path[len("/tools/") :]
            try:
                args = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                result = self._run_coro(self.dispatch_tool(tool_name, args))
                return 200, result
            except KeyError as exc:
                logger.warning("HTTP tool %s not found: %s", tool_name, exc)
                return 404, {"error": str(exc)}
            except Exception as exc:
                logger.exception("HTTP tool %s failed: %s", tool_name, exc)
                return 400, {"error": str(exc)}

        if path == "/mcp" and method == "POST":
            try:
                rpc = json.loads(raw_body.decode("utf-8"))
            except json.JSONDecodeError as exc:
                return 400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}

            rpc_id = rpc.get("id")
            rpc_method = rpc.get("method", "")
            params = rpc.get("params") or {}

            if "id" not in rpc or rpc_method.startswith("notifications/"):
                return 202, {}

            if rpc_method == "initialize":
                return 200, {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {
                            "name": self.settings.harness_name,
                            "version": self.settings.harness_version,
                        },
                    },
                }

            if rpc_method == "tools/list":
                return 200, {"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": MCP_TOOLS_SCHEMA}}

            if rpc_method == "tools/call":
                tool_name = params.get("name", "")
                arguments = params.get("arguments") or {}
                try:
                    result = self._run_coro(self.dispatch_tool(tool_name, arguments))
                    return 200, {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(result)}],
                            "structuredContent": result,
                            "isError": False,
                        },
                    }
                except Exception as exc:
                    logger.exception("MCP tools/call '%s' failed: %s", tool_name, exc)
                    return 200, {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {
                            "content": [{"type": "text", "text": str(exc)}],
                            "isError": True,
                        },
                    }

            return 400, {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {"code": -32601, "message": f"Method not found: {rpc_method}"},
            }

        return 404, {"error": f"Route not found: {method} {path}"}

    def start_background(self, host: str = "127.0.0.1", port: int = 0) -> int:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length) if length > 0 else b""
                hdrs = {k: v for k, v in self.headers.items()}
                status, body_dict = owner.handle_http_request(
                    method=method,
                    path=self.path,
                    headers=hdrs,
                    raw_body=raw_body,
                )
                self.send_response(status)
                if status == 405:
                    self.send_header("Allow", "POST")
                if status == 202 and not body_dict:
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                encoded = json.dumps(body_dict).encode("utf-8")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

            def do_DELETE(self) -> None:
                self._handle("DELETE")

        self._httpd = ThreadingHTTPServer((host, port), Handler)
        actual_port = self._httpd.server_address[1]
        self._http_thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._http_thread.start()
        return actual_port

    def serve_forever(self, host: Optional[str] = None, port: Optional[int] = None) -> None:
        bind_host = host or self.settings.harness_host
        bind_port = port if port is not None else self.settings.harness_port
        actual = self.start_background(bind_host, bind_port)
        print(f"Verified Delivery Harness listening on http://{bind_host}:{actual}")
        assert self._http_thread is not None
        self._http_thread.join()

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._loop_thread.is_alive():
            self._loop_thread.join(timeout=2.0)
        if not self._loop.is_closed():
            self._loop.close()