"""Async MCP client with token scoping, 503/transport exponential backoff, and idempotency keys."""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
import random
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from typing import Any, Dict, Optional, Protocol

logger = logging.getLogger("delivery_harness.world.client")

RETRYABLE_HTTP_STATUSES = {429, 502, 503, 504}


class WorldTransport(Protocol):
    async def call_tool(self, token: str, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        ...


class TransientServiceError(RuntimeError):
    """Raised on 503 / temporary service or network outage so caller can safely retry."""


class HttpMcpWorldTransport:
    """Connects over HTTP/HTTPS (Streamable HTTP / JSON-RPC) to any MCP World server."""

    def __init__(self, mcp_url: str, timeout: float = 45.0) -> None:
        self.mcp_url = mcp_url
        self.timeout = timeout
        self._sessions: Dict[str, str] = {}

    def _raw_post(
        self,
        token: str,
        payload: Dict[str, Any],
        session_id: Optional[str] = None,
    ) -> tuple[int, Optional[str], Dict[str, Any]]:
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if session_id:
            headers["Mcp-Session-Id"] = session_id

        req = urllib.request.Request(
            self.mcp_url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                if resp.status in RETRYABLE_HTTP_STATUSES:
                    raise TransientServiceError(f"Service unavailable ({resp.status})")
                new_sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
                raw = resp.read().decode("utf-8", errors="replace").strip()
                if not raw:
                    return resp.status, new_sid, {}
                if "data:" in raw and not raw.lstrip().startswith("{"):
                    data_lines = [ln[5:].strip() for ln in raw.splitlines() if ln.startswith("data:")]
                    raw = data_lines[-1] if data_lines else "{}"
                return resp.status, new_sid, json.loads(raw or "{}")
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code in RETRYABLE_HTTP_STATUSES:
                raise TransientServiceError(f"HTTP {exc.code}: {err_body[:200]}") from exc
            err = RuntimeError(f"HTTP {exc.code} from World MCP ({self.mcp_url}): {err_body[:300]}")
            setattr(err, "http_status", exc.code)
            raise err from exc
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            raise TransientServiceError(f"Transport error calling World MCP ({self.mcp_url}): {exc}") from exc

    def _ensure_session(self, token: str) -> Optional[str]:
        if token in self._sessions:
            return self._sessions[token]
        _, sid, _ = self._raw_post(
            token,
            {
                "jsonrpc": "2.0",
                "id": str(uuid.uuid4()),
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "verified-delivery-harness-world", "version": "1.0.0"},
                },
            },
        )
        if sid:
            self._sessions[token] = sid
            try:
                self._raw_post(token, {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}, sid)
            except Exception:
                pass
        return sid

    def _post_sync(self, token: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        sid = self._ensure_session(token)
        try:
            _, new_sid, data = self._raw_post(token, payload, sid)
            if new_sid:
                self._sessions[token] = new_sid
            return data
        except RuntimeError as exc:
            if isinstance(exc, TransientServiceError):
                raise
            http_status = getattr(exc, "http_status", None)
            msg_low = str(exc).lower()
            if http_status in (400, 404) or any(
                tok in msg_low for tok in ("mcp-session-id", "session expired", "unknown session", "invalid session")
            ):
                self._sessions.pop(token, None)
                sid = self._ensure_session(token)
                _, new_sid, data = self._raw_post(token, payload, sid)
                if new_sid:
                    self._sessions[token] = new_sid
                return data
            raise

    async def call_tool(self, token: str, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        payload = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
        data = await asyncio.to_thread(self._post_sync, token, payload)

        if "error" in data:
            msg = data["error"].get("message", str(data["error"]))
            if "503" in msg or "unavailable" in msg.lower():
                raise TransientServiceError(msg)
            raise RuntimeError(f"World MCP error on {tool_name}: {msg}")

        result = data.get("result", {})
        if result.get("isError"):
            err_text = "".join(
                b.get("text", "") for b in result.get("content", []) if b.get("type") == "text"
            )
            if "503" in err_text or "unavailable" in err_text.lower():
                raise TransientServiceError(err_text)
            raise RuntimeError(f"Tool {tool_name} failed: {err_text}")

        if "structuredContent" in result and isinstance(result["structuredContent"], dict):
            return result["structuredContent"]

        for block in result.get("content", []):
            if block.get("type") == "text":
                try:
                    return json.loads(block["text"])
                except json.JSONDecodeError:
                    return {"text": block["text"]}
        return result

    async def list_tools(self, token: str) -> list[Dict[str, Any]]:
        payload = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": "tools/list",
            "params": {},
        }
        data = await asyncio.to_thread(self._post_sync, token, payload)
        result = data.get("result") or {}
        tools = result.get("tools") or []
        return [t for t in tools if isinstance(t, dict)]


class WorldClient:
    """High-level wrapper over World MCP with strict factory_token vs app_token scoping."""

    _IN_PROCESS_TRANSPORTS: Dict[str, WorldTransport] = {}

    @classmethod
    def register_in_process_transport(cls, mcp_url: str, transport: WorldTransport) -> None:
        cls._IN_PROCESS_TRANSPORTS[mcp_url] = transport

    def __init__(
        self,
        mcp_url: str,
        factory_token: Optional[str] = None,
        app_token: Optional[str] = None,
        max_retries: Optional[int] = None,
        base_backoff: Optional[float] = None,
        max_questions: int = 60,
    ) -> None:
        self.mcp_url = mcp_url
        self.factory_token = factory_token
        self.app_token = app_token
        in_process = mcp_url in self._IN_PROCESS_TRANSPORTS
        self.max_retries = max_retries if max_retries is not None else (4 if in_process else 5)
        self.base_backoff = base_backoff if base_backoff is not None else (0.05 if in_process else 1.5)
        self.max_questions = max_questions
        self._transport: WorldTransport = self._IN_PROCESS_TRANSPORTS.get(
            mcp_url, HttpMcpWorldTransport(mcp_url)
        )
        self._questions_asked = 0

    def _require_factory_token(self) -> str:
        if not self.factory_token:
            raise PermissionError("Factory token required for this operation; deployed app runtime does not hold it.")
        return self.factory_token

    def _require_app_or_factory_token(self) -> str:
        token = self.app_token or self.factory_token
        if not token:
            raise PermissionError("No world token available")
        return token

    async def call_with_retry(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        *,
        use_factory_token: bool = False,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        token = self._require_factory_token() if use_factory_token else self._require_app_or_factory_token()
        args = dict(arguments)
        if idempotency_key is not None:
            args["idempotency_key"] = idempotency_key

        scope = "factory" if use_factory_token else "app"
        t0 = time.perf_counter()
        last_err: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            try:
                res = await self._transport.call_tool(token, tool_name, args)
                ms = (time.perf_counter() - t0) * 1000.0
                ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                preview = str(res)
                if len(preview) > 140:
                    preview = preview[:137] + "..."
                print(f"[{ts}] [world] {tool_name} ({scope}, attempt={attempt+1}) -> OK ({ms:.0f}ms) res={preview}", flush=True)
                return res
            except TransientServiceError as exc:
                last_err = exc
                if attempt < self.max_retries:
                    delay = min(self.base_backoff * (2 ** attempt), 20.0)
                    if self.base_backoff >= 0.5:
                        delay += random.uniform(0.0, min(1.5, delay * 0.25))
                    ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                    print(
                        f"[{ts}] [world] {tool_name} ({scope}, attempt={attempt+1}) -> RETRY in {delay:.2f}s ({exc})",
                        flush=True,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise
        raise last_err or RuntimeError(f"Failed calling {tool_name}")

    async def list_tools(self) -> list[Dict[str, Any]]:
        list_fn = getattr(self._transport, "list_tools", None)
        if not callable(list_fn):
            return []
        candidates: list[tuple[str, str]] = []
        if self.factory_token:
            candidates.append(("factory", self.factory_token))
        if self.app_token and self.app_token != self.factory_token:
            candidates.append(("app", self.app_token))
        if not candidates:
            return []

        last_err: Optional[Exception] = None
        for scope, token in candidates:
            for attempt in range(self.max_retries + 1):
                try:
                    tools = await list_fn(token)
                    if tools:
                        return tools
                    break
                except TransientServiceError as exc:
                    last_err = exc
                    if attempt < self.max_retries:
                        delay = min(self.base_backoff * (2 ** attempt), 20.0)
                        if self.base_backoff >= 0.5:
                            delay += random.uniform(0.0, min(1.5, delay * 0.25))
                        await asyncio.sleep(delay)
                        continue
                    logger.warning("list_tools (%s) exhausted retries: %s", scope, exc)
                except Exception as exc:
                    last_err = exc
                    logger.warning("list_tools (%s) failed: %s", scope, exc)
                    break
        if last_err is not None:
            logger.warning("list_tools returned empty after fallback attempts: %s", last_err)
        return []

    async def view(self) -> Dict[str, Any]:
        return await self.call_with_retry("view", {}, use_factory_token=bool(self.factory_token))

    async def ask_person(self, persona_id: str, question: str) -> str:
        if len(question) > 500:
            question = question[:497] + "..."
        if self._questions_asked >= self.max_questions:
            raise RuntimeError(f"Exceeded maximum {self.max_questions} ask_person questions per order")
        self._questions_asked += 1
        res = await self.call_with_retry(
            "ask_person",
            {"persona_id": persona_id, "question": question},
            use_factory_token=True,
        )
        if isinstance(res, dict):
            data = res.get("data")
            if isinstance(data, dict):
                for key in ("reply", "answer", "text"):
                    if isinstance(data.get(key), str):
                        return data[key]
            for key in ("answer", "reply", "text"):
                if isinstance(res.get(key), str):
                    return res[key]
        return str(res)

    async def mark_build_complete(self, order_id: str, release: Dict[str, Any]) -> Dict[str, Any]:
        return await self.call_with_retry(
            "mark_build_complete",
            {"order_id": order_id, "release": release},
            use_factory_token=True,
        )

    async def report_change_live(self, order_id: str, version: str, commit_sha: str) -> Dict[str, Any]:
        return await self.call_with_retry(
            "report_change_live",
            {"order_id": order_id, "version": version, "commit_sha": commit_sha},
            use_factory_token=True,
        )

    async def practice_reset(self) -> Dict[str, Any]:
        return await self.call_with_retry("practice_reset", {}, use_factory_token=True)
