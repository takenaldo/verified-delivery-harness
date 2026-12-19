"""Routes live deliver() calls to the active app version with request_id idempotency."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Dict

from delivery_harness.ledger.store import AuditLedger
from delivery_harness.models import DeliverRequest, DeliverResponse, DeliveryStatus
from delivery_harness.runtime.blue_green import BlueGreenRuntimeManager


class TrafficChannel:
    """Enforces exactly-once request_id semantics, virtual_now forwarding, and deadlines."""

    def __init__(
        self,
        *,
        db_path: Path,
        runtime: BlueGreenRuntimeManager,
        ledger: AuditLedger,
        default_timeout_seconds: float = 60.0,
    ) -> None:
        self.db_path = db_path
        self.runtime = runtime
        self.ledger = ledger
        self.default_timeout_seconds = default_timeout_seconds
        self._db_lock = threading.Lock()
        self._inflight_events: Dict[str, asyncio.Event] = {}
        self._inflight_lock = asyncio.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._db_lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS idempotent_deliveries (
                    request_id TEXT PRIMARY KEY,
                    product_id TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )

    def _get_cached(self, request_id: str) -> DeliverResponse | None:
        with self._db_lock, self._connect() as conn:
            row = conn.execute(
                "SELECT response_json FROM idempotent_deliveries WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if row:
                return DeliverResponse.from_dict(json.loads(row["response_json"]))
            return None

    def _save_cached(self, resp: DeliverResponse, product_id: str) -> None:
        with self._db_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO idempotent_deliveries (request_id, product_id, response_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (resp.request_id, product_id, json.dumps(resp.to_dict()), time.time()),
            )

    async def deliver(self, req: DeliverRequest, timeout_seconds: float | None = None) -> DeliverResponse:
        t0 = time.perf_counter()

        cached = self._get_cached(req.request_id)
        if cached is not None:
            elapsed = (time.perf_counter() - t0) * 1000.0
            self.ledger.record_delivery(
                product_id=req.product_id,
                request_id=req.request_id,
                kind=req.kind,
                served_by_version=cached.served_by_version,
                status=cached.status.value,
                latency_ms=elapsed,
                duplicate_replay=True,
            )
            return cached

        async with self._inflight_lock:
            cached = self._get_cached(req.request_id)
            if cached is not None:
                return cached
            if req.request_id in self._inflight_events:
                waiter = self._inflight_events[req.request_id]
                is_owner = False
            else:
                waiter = asyncio.Event()
                self._inflight_events[req.request_id] = waiter
                is_owner = True

        if not is_owner:
            await waiter.wait()
            resolved = self._get_cached(req.request_id)
            if resolved is not None:
                return resolved

        try:
            try:
                slot = await self.runtime.acquire_active_slot(req.product_id)
            except Exception as slot_exc:
                response = DeliverResponse(
                    request_id=req.request_id,
                    status=DeliveryStatus.DEFERRED,
                    served_by_version="v0",
                    summary=f"Delivery deferred: {slot_exc}",
                )
                # Do NOT cache "v0" misses so retries after deployment completes are routed live.
                elapsed = (time.perf_counter() - t0) * 1000.0
                self.ledger.record_delivery(
                    product_id=req.product_id,
                    request_id=req.request_id,
                    kind=req.kind,
                    served_by_version="v0",
                    status=response.status.value,
                    latency_ms=elapsed,
                    duplicate_replay=False,
                )
                return response

            try:
                deadline = timeout_seconds or self.default_timeout_seconds
                status, summary = await asyncio.wait_for(
                    self.runtime.invoke_slot(slot, req.kind, req.virtual_now, req.payload),
                    timeout=deadline,
                )
            finally:
                await self.runtime.release_slot(slot)

            response = DeliverResponse(
                request_id=req.request_id,
                status=status,
                served_by_version=slot.version,
                summary=summary,
            )
            self._save_cached(response, req.product_id)
            elapsed = (time.perf_counter() - t0) * 1000.0
            self.ledger.record_delivery(
                product_id=req.product_id,
                request_id=req.request_id,
                kind=req.kind,
                served_by_version=slot.version,
                status=status.value,
                latency_ms=elapsed,
                duplicate_replay=False,
            )
            return response
        finally:
            async with self._inflight_lock:
                ev = self._inflight_events.pop(req.request_id, None)
                if ev:
                    ev.set()