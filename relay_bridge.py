#!/usr/bin/env python3
"""Low-latency, concurrent MCP Streamable HTTP Relay worker with verbose structured logs."""

from __future__ import annotations

import http.client
import json
import os
import random
import ssl
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from delivery_harness.config import HarnessSettings
from delivery_harness.front_door.server import FrontDoorServer

RETRYABLE_HTTP_STATUSES = {429, 502, 503, 504}


class RelayHttpError(RuntimeError):
    """Raised on non-2xx HTTP responses from the MCP relay with status code preserved."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


def log(msg: str, *, err: bool = False) -> None:
    stream = sys.stderr if err else sys.stdout
    print(f"[{_ts()}] {msg}", file=stream, flush=True)


def _summarize_args(tool_name: Optional[str], args: Dict[str, Any]) -> str:
    if not isinstance(args, dict) or not args:
        return "{}"
    safe: Dict[str, Any] = {}
    for k, v in args.items():
        if k in ("world", "model_gateway"):
            if isinstance(v, dict):
                safe[k] = {sk: ("***" if "token" in sk or "key" in sk else sv) for sk, sv in v.items()}
            else:
                safe[k] = "***"
        elif k == "request_text" and isinstance(v, str) and len(v) > 80:
            safe[k] = v[:77] + "..."
        elif k == "payload" and isinstance(v, dict):
            safe[k] = {pk: v[pk] for pk in list(v.keys())[:6]}
        else:
            safe[k] = v
    rendered = json.dumps(safe, default=str)
    return rendered if len(rendered) <= 260 else rendered[:257] + "..."


def load_dotenv(path: Path = Path(".env"), override: bool = True) -> None:
    """Load variables from a local .env file.

    Strips a leading ``export `` and, by default, overrides stale shell
    variables so a locally present .env always wins.
    """
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[len("export "):]
        if "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if override or k not in os.environ:
            os.environ[k] = v


class KeepAliveRelayClient:
    """Thread-local keep-alive HTTPS client for MCP Streamable HTTP relay calls."""

    def __init__(self, relay_url: str, relay_key: str) -> None:
        self.relay_url = relay_url
        self.relay_key = relay_key
        parsed = urllib.parse.urlparse(relay_url)
        self.host = parsed.hostname or "simhours.10academy.org"
        self.port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self.path = parsed.path or "/api/mcp/relay"
        if parsed.query:
            self.path = f"{self.path}?{parsed.query}"
        self.use_ssl = parsed.scheme == "https"
        self._local = threading.local()
        self._state_lock = threading.Lock()
        self.session_id: Optional[str] = None
        self.tool_schemas: Dict[str, Dict[str, Any]] = {}

    def _get_session_id(self) -> Optional[str]:
        with self._state_lock:
            return self.session_id

    def _set_session_id(self, sid: Optional[str]) -> None:
        with self._state_lock:
            self.session_id = sid

    def _get_conn(self, timeout: float) -> http.client.HTTPConnection:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.timeout = timeout
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
            return conn
        if self.use_ssl:
            ctx = ssl.create_default_context()
            conn = http.client.HTTPSConnection(self.host, self.port, timeout=timeout, context=ctx)
        else:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        self._local.conn = conn
        return conn

    def _reset_conn(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    @staticmethod
    def _compute_backoff(attempt: int, retry_after: Optional[str] = None, cap: float = 20.0) -> float:
        if retry_after:
            try:
                return min(max(float(retry_after.strip()), 0.5), 30.0)
            except ValueError:
                pass
        base = min(2.0 * (2 ** attempt), cap)
        return base + random.uniform(0.0, min(1.0, base * 0.25))

    def _post_rpc(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        is_notification: bool = False,
        timeout: float = 45.0,
        max_attempts: int = 5,
    ) -> Tuple[int, Dict[str, Any]]:
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if not is_notification:
            payload["id"] = str(uuid.uuid4())
        if params is not None:
            payload["params"] = params

        raw = json.dumps(payload).encode("utf-8")
        for attempt in range(max_attempts):
            headers = {
                "Host": self.host,
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {self.relay_key}",
                "Connection": "keep-alive",
            }
            sid = self._get_session_id()
            if sid:
                headers["Mcp-Session-Id"] = sid

            conn = self._get_conn(timeout)
            try:
                conn.request("POST", self.path, body=raw, headers=headers)
                resp = conn.getresponse()
                status = resp.status
                new_sid = resp.getheader("Mcp-Session-Id") or resp.getheader("mcp-session-id")
                if new_sid:
                    self._set_session_id(new_sid)
                text = resp.read().decode("utf-8", errors="replace").strip()

                if status in RETRYABLE_HTTP_STATUSES and attempt < max_attempts - 1:
                    wait_s = self._compute_backoff(attempt, resp.getheader("Retry-After"))
                    log(
                        f"[relay] HTTP {status} on {method}; retrying in {wait_s:.1f}s "
                        f"({attempt + 1}/{max_attempts - 1})..."
                    )
                    time.sleep(wait_s)
                    continue

                if status >= 400:
                    if status in (400, 404) and sid:
                        self._set_session_id(None)
                    raise RelayHttpError(status, f"HTTP {status} from relay ({method}): {text[:300]}")

                if not text:
                    return status, {}
                if "data:" in text and not text.lstrip().startswith("{"):
                    data_lines = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")]
                    text = data_lines[-1] if data_lines else "{}"
                return status, json.loads(text or "{}")
            except (http.client.HTTPException, OSError, BrokenPipeError, ConnectionError) as exc:
                self._reset_conn()
                if attempt >= max_attempts - 1:
                    raise
                wait_s = self._compute_backoff(attempt, cap=10.0) if attempt > 0 else 0.25
                log(
                    f"[relay] socket recycled ({type(exc).__name__}), retrying {method} "
                    f"in {wait_s:.2f}s ({attempt + 1}/{max_attempts - 1})..."
                )
                if wait_s > 0:
                    time.sleep(wait_s)
        return 500, {}

    def connect(self) -> None:
        self._set_session_id(None)
        self._post_rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "verified-delivery-harness-relay", "version": "1.0.0"},
            },
            timeout=25.0,
            max_attempts=4,
        )
        try:
            self._post_rpc("notifications/initialized", {}, is_notification=True, timeout=15.0, max_attempts=2)
        except Exception:
            pass

        _, listed = self._post_rpc("tools/list", {}, timeout=25.0, max_attempts=4)
        tools = (listed.get("result") or {}).get("tools") or []
        self.tool_schemas = {
            t["name"]: t.get("inputSchema") or {} for t in tools if isinstance(t, dict) and "name" in t
        }
        log(f"[relay] Connected ({self.host}{self.path}), tools={list(self.tool_schemas.keys())}")

    def call_tool(
        self,
        name: str,
        arguments: Dict[str, Any],
        timeout: float = 45.0,
        max_attempts: int = 5,
    ) -> Any:
        _, rpc = self._post_rpc(
            "tools/call",
            {"name": name, "arguments": arguments},
            timeout=timeout,
            max_attempts=max_attempts,
        )
        if "error" in rpc:
            raise RuntimeError(f"Relay RPC error in {name}: {rpc['error']}")
        res = rpc.get("result") or {}
        if isinstance(res, dict):
            if res.get("isError"):
                raise RuntimeError(f"Relay tool {name} returned isError=True: {res}")
            if "structuredContent" in res and res["structuredContent"] is not None:
                return res["structuredContent"]
            for block in res.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "text":
                    txt = block.get("text", "")
                    try:
                        return json.loads(txt)
                    except Exception:
                        return txt
        return res


def _extract_item(polled: Any) -> Tuple[Optional[str], Optional[str], Dict[str, Any], Optional[Dict[str, Any]]]:
    if not isinstance(polled, dict) or not polled:
        return None, None, {}, None

    item = polled.get("item") if isinstance(polled.get("item"), dict) else polled
    if not item or item.get("empty") is True or item.get("timeout") is True:
        return None, None, {}, None

    msg_id = None
    for k in ("message_id", "item_id", "id", "delivery_id", "call_id"):
        if item.get(k):
            msg_id = str(item[k])
            break
    if not msg_id:
        return None, None, {}, None

    inner = item.get("request") or item.get("rpc") or item.get("message") or item.get("body") or item
    if isinstance(inner, str):
        try:
            inner = json.loads(inner)
        except Exception:
            inner = {}

    if isinstance(inner, dict) and "jsonrpc" in inner:
        return msg_id, None, {}, inner

    tool_name = None
    for k in ("tool", "tool_name", "name", "method"):
        if isinstance(item.get(k), str) and item[k]:
            tool_name = item[k]
            break
        if isinstance(inner, dict) and isinstance(inner.get(k), str) and inner[k]:
            tool_name = inner[k]
            break

    args: Dict[str, Any] = {}
    for src in (inner, item):
        if not isinstance(src, dict):
            continue
        for k in ("arguments", "input", "params", "args", "payload"):
            val = src.get(k)
            if isinstance(val, str):
                try:
                    val = json.loads(val)
                except Exception:
                    val = None
            if isinstance(val, dict):
                args = val
                break
        if args:
            break

    return msg_id, tool_name, args, None


def main() -> None:
    load_dotenv()
    relay_url = os.getenv("SIMHOURS_RELAY_URL", "https://simhours.10academy.org/api/mcp/relay").strip()
    relay_key = os.getenv("SIMHOURS_RELAY_KEY", "").strip()
    if not relay_key:
        log("Error: Set SIMHOURS_RELAY_KEY in .env first.", err=True)
        sys.exit(1)

    log("[relay] Initializing FrontDoorServer & DeliveryOrchestrator...")
    settings = HarnessSettings.from_env()
    server = FrontDoorServer(settings=settings)
    client = KeepAliveRelayClient(relay_url=relay_url, relay_key=relay_key)
    pool = ThreadPoolExecutor(max_workers=8)
    last_heartbeat = time.monotonic()

    def ack_message(msg_id: str) -> None:
        try:
            client.call_tool("endpoint_inbox_ack", {"message_id": msg_id}, timeout=15.0, max_attempts=4)
            log(f"[relay] ack id={msg_id} -> OK")
        except Exception as exc:
            log(f"[relay] ack id={msg_id} -> WARN: {exc}", err=True)

    def handle_message(
        msg_id: str, tool_name: Optional[str], tool_args: Dict[str, Any], raw_rpc: Optional[Dict[str, Any]]
    ) -> None:
        t0 = time.perf_counter()
        try:
            if raw_rpc is not None and raw_rpc.get("method") == "tools/call":
                p = raw_rpc.get("params") or {}
                tool_name = p.get("name")
                tool_args = p.get("arguments") or {}
                raw_rpc = None

            log(f"[relay] <- INBOX id={msg_id} tool={tool_name or 'rpc'} args={_summarize_args(tool_name, tool_args)}")

            if tool_name == "describe":
                output = server.orchestrator.describe().to_dict()
            elif tool_name == "order_status":
                output = server.orchestrator.order_status(str(tool_args["order_id"])).to_dict()
            elif tool_name:
                output = server._run_coro(server.dispatch_tool(tool_name, tool_args))
            elif raw_rpc is not None:
                status, resp = server._dispatch_authenticated_request(
                    method="POST",
                    path="/mcp",
                    raw_body=json.dumps(raw_rpc).encode("utf-8"),
                )
                if status >= 400:
                    raise RuntimeError(json.dumps(resp))
                res = resp.get("result") or {}
                if isinstance(res, dict) and res.get("isError"):
                    raise RuntimeError(json.dumps(res.get("content") or res))
                output = res.get("structuredContent") if isinstance(res, dict) and "structuredContent" in res else res
            else:
                raise ValueError("Unrecognized relay message payload")

            client.call_tool(
                "endpoint_reply",
                {"message_id": msg_id, "output": output},
                timeout=20.0,
                max_attempts=6,
            )
            ms = (time.perf_counter() - t0) * 1000.0
            out_preview = json.dumps(output, default=str)
            if len(out_preview) > 220:
                out_preview = out_preview[:217] + "..."
            log(f"[relay] -> REPLY id={msg_id} tool={tool_name or 'rpc'} -> OK ({ms:.0f}ms) out={out_preview}")
        except Exception as exc:
            ms = (time.perf_counter() - t0) * 1000.0
            log(f"[relay] -> REPLY id={msg_id} tool={tool_name or 'rpc'} -> ERROR ({ms:.0f}ms): {exc}", err=True)
            traceback.print_exc(file=sys.stderr)
            try:
                client.call_tool(
                    "endpoint_reply",
                    {"message_id": msg_id, "error": str(exc)},
                    timeout=20.0,
                    max_attempts=5,
                )
            except Exception as reply_exc:
                log(f"[relay] failed to send error reply for {msg_id}: {reply_exc}", err=True)

    poll_failures = 0
    while True:
        try:
            if not client.tool_schemas:
                client.connect()
                log("[relay] Long-polling endpoint_inbox_next (wait_s=20)...")

            polled = client.call_tool("endpoint_inbox_next", {"wait_s": 20}, timeout=45.0, max_attempts=3)
            poll_failures = 0
            msg_id, tool_name, tool_args, raw_rpc = _extract_item(polled)
            if not msg_id:
                now = time.monotonic()
                if now - last_heartbeat >= 60.0:
                    active_orders = {
                        oid: f"{rec.state.value}/{rec.stage}"
                        for oid, rec in server.orchestrator.orders.items()
                    }
                    log(f"[relay] heartbeat: polling active | orders={active_orders or 'none'}")
                    last_heartbeat = now
                continue

            last_heartbeat = time.monotonic()
            pool.submit(ack_message, msg_id)
            pool.submit(handle_message, msg_id, tool_name, tool_args, raw_rpc)

        except KeyboardInterrupt:
            log("[relay] Stopping relay bridge...")
            pool.shutdown(wait=False)
            server.stop()
            break
        except Exception as exc:
            poll_failures += 1
            log(f"[relay] poll warning: {exc}", err=True)
            is_transient_http = isinstance(exc, RelayHttpError) and exc.status in RETRYABLE_HTTP_STATUSES
            if not is_transient_http:
                if (isinstance(exc, RelayHttpError) and exc.status in (400, 404)) or "session" in str(exc).lower():
                    client.tool_schemas = {}
                    client._set_session_id(None)
            client._reset_conn()
            sleep_s = min(3.0 * (2 ** min(poll_failures - 1, 3)), 20.0) + random.uniform(0.0, 2.0)
            time.sleep(sleep_s)


if __name__ == "__main__":
    main()
