"""Persistent SQLite ledger recording stage executions and live delivery telemetry."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict


class AuditLedger:
    """Thread-safe SQLite ledger answering cost, stage, commit, and per-delivery queries."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS stage_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    run_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    harness TEXT NOT NULL,
                    model TEXT NOT NULL,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    cost_usd REAL NOT NULL DEFAULT 0.0,
                    duration_ms REAL NOT NULL DEFAULT 0.0,
                    outcome TEXT NOT NULL,
                    commit_sha TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS delivery_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    product_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    served_by_version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    latency_ms REAL NOT NULL DEFAULT 0.0,
                    tokens_used INTEGER NOT NULL DEFAULT 0,
                    cost_usd REAL NOT NULL DEFAULT 0.0,
                    duplicate_replay INTEGER NOT NULL DEFAULT 0
                );
                """
            )

    def record_stage(
        self,
        *,
        run_id: str,
        order_id: str,
        product_id: str,
        stage: str,
        harness: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float,
        duration_ms: float,
        outcome: str,
        commit_sha: str = "",
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO stage_runs (
                    ts, run_id, order_id, product_id, stage, harness, model,
                    prompt_tokens, completion_tokens, cost_usd, duration_ms, outcome, commit_sha
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time(),
                    run_id,
                    order_id,
                    product_id,
                    stage,
                    harness,
                    model,
                    prompt_tokens,
                    completion_tokens,
                    cost_usd,
                    duration_ms,
                    outcome,
                    commit_sha,
                ),
            )

    def record_delivery(
        self,
        *,
        product_id: str,
        request_id: str,
        kind: str,
        served_by_version: str,
        status: str,
        latency_ms: float,
        tokens_used: int = 0,
        cost_usd: float = 0.0,
        duplicate_replay: bool = False,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO delivery_events (
                    ts, product_id, request_id, kind, served_by_version,
                    status, latency_ms, tokens_used, cost_usd, duplicate_replay
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time(),
                    product_id,
                    request_id,
                    kind,
                    served_by_version,
                    status,
                    latency_ms,
                    tokens_used,
                    cost_usd,
                    1 if duplicate_replay else 0,
                ),
            )

    def run_cost_usd(self, run_id: str) -> float:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM stage_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            return float(row["total"]) if row else 0.0

    def summary(self) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            stages = [dict(r) for r in conn.execute("SELECT * FROM stage_runs ORDER BY id ASC").fetchall()]
            deliveries = [dict(r) for r in conn.execute("SELECT * FROM delivery_events ORDER BY id ASC").fetchall()]
            total_stage_cost = sum(s["cost_usd"] for s in stages)
            total_delivery_cost = sum(d["cost_usd"] for d in deliveries)
            return {
                "stage_runs_count": len(stages),
                "total_stage_cost_usd": round(total_stage_cost, 6),
                "deliveries_count": len(deliveries),
                "total_delivery_cost_usd": round(total_delivery_cost, 6),
                "stages": stages,
                "deliveries": deliveries,
            }
