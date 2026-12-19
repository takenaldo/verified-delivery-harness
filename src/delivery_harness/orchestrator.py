"""End-to-end Polyglot Delivery Harness Orchestrator."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import time
import traceback
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from delivery_harness.builder.synthesizer import AppSynthesizer

logger = logging.getLogger("delivery_harness.orchestrator")
from delivery_harness.config import HarnessSettings
from delivery_harness.discovery.engine import DiscoveryEngine
from delivery_harness.examiner.holdout import IsolatedExaminer
from delivery_harness.gate.verifier import ReleaseGate
from delivery_harness.guardrails.engine import GuardrailEngine
from delivery_harness.ledger.store import AuditLedger
from delivery_harness.models import (
    DeliverRequest,
    DeliverResponse,
    DescribeResponse,
    OrderKind,
    OrderState,
    OrderStatusResponse,
    ProductMold,
    ReleaseRecord,
    SubmitOrderRequest,
    SubmitOrderResponse,
)
from delivery_harness.repo_manager.manager import ProductRepoManager
from delivery_harness.routing.router import ModelRouter
from delivery_harness.runtime.blue_green import BlueGreenRuntimeManager
from delivery_harness.traffic.channel import TrafficChannel
from delivery_harness.watching.watcher import TelemetryWatcher
from delivery_harness.world.client import WorldClient


PRESERVED_REPO_ENTRIES = (".git", ".vcs_fallback", "ISSUES.json", "runtime_state.json")

_LIST_RESERVED_COLS = {"records", "actions", "approvals", "notes", "replies", "posts", "idempotency_seen"}
_LIST_VERB_PREFIXES = {"list", "get", "fetch", "find", "records", "actions", "idempotency_seen"}
_REQUIRED_MOLD_KEYS = ("product_id", "version", "client_name", "summary", "services", "event_kinds", "rules")


def _clear_stale_repo_files(repo_dir: Path) -> None:
    """Removes prior generated files and caches while preserving Git metadata, issues, and runtime state."""
    if not repo_dir.exists():
        return
    for entry in list(repo_dir.iterdir()):
        if entry.name in PRESERVED_REPO_ENTRIES:
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)


def _dedupe_colliding_root_tests(repo_files: Dict[str, str]) -> list[str]:
    """Drops root-level test_*.py files if an identical basename also exists under tests/ (prevents pytest mismatch)."""
    tests_basenames = {
        Path(rel.replace("\\", "/")).name
        for rel in repo_files
        if rel.replace("\\", "/").startswith("tests/") and Path(rel).name.startswith("test_") and rel.endswith(".py")
    }
    dropped: list[str] = []
    for rel in list(repo_files.keys()):
        norm = rel.replace("\\", "/")
        if "/" not in norm and norm in tests_basenames:
            repo_files.pop(rel, None)
            dropped.append(rel)
    return dropped


class InMemorySandboxTransport:
    """Domain-agnostic sandbox world executing arbitrary MCP tool calls for holdout verification."""

    def __init__(self, seed_state: Dict[str, Any]) -> None:
        self.state: Dict[str, Any] = {
            "tickets": copy.deepcopy(seed_state.get("tickets", {})),
            "records": copy.deepcopy(seed_state.get("records", {})),
            "actions": [],
            "approvals": [],
            "notes": [],
            "replies": [],
            "posts": [],
            "idempotency_seen": {},
        }
        for k, v in seed_state.items():
            if k not in self.state:
                self.state[k] = copy.deepcopy(v)

    async def call_tool(self, token: str, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        idem_key = arguments.get("idempotency_key")
        if idem_key and idem_key in self.state["idempotency_seen"]:
            return self.state["idempotency_seen"][idem_key]

        res: Dict[str, Any]
        if tool_name == "helpdesk_get_ticket":
            tid = arguments.get("ticket_id", "")
            if tid in self.state["tickets"]:
                res = copy.deepcopy(self.state["tickets"][tid])
            else:
                res = {"ticket_id": tid}
        elif tool_name == "helpdesk_reply":
            self.state["replies"].append(dict(arguments))
            res = {"ok": True}
        elif tool_name == "helpdesk_note":
            self.state["notes"].append(dict(arguments))
            res = {"ok": True}
        elif tool_name == "helpdesk_set_status":
            tid = arguments.get("ticket_id", "")
            status = arguments.get("status")
            if not tid or status is None:
                return {"ok": False, "error": "missing ticket_id or status"}
            if tid in self.state["tickets"]:
                self.state["tickets"][tid]["status"] = status
            res = {"ok": True}
        elif tool_name == "teamchat_request_approval":
            app_id = f"APP-{len(self.state['approvals']) + 1}"
            rec = {"approval_id": app_id, **arguments}
            self.state["approvals"].append(rec)
            res = {"approval_id": app_id}
        elif tool_name == "teamchat_post":
            self.state["posts"].append(dict(arguments))
            res = {"ok": True}
        elif tool_name.endswith("_list") or "_list_" in tool_name or tool_name.startswith("list_"):
            parts = [p for p in tool_name.lower().split("_") if p]
            matched_col: Optional[str] = None
            for part in parts:
                for cand in (part, f"{part}s"):
                    if (
                        cand in self.state
                        and cand not in _LIST_RESERVED_COLS
                        and isinstance(self.state[cand], (dict, list))
                    ):
                        matched_col = cand
                        break
                if matched_col is not None:
                    break
            prefix = parts[0] if parts else ""
            rows: list[Any] = []
            if matched_col is not None:
                col_val = self.state.get(matched_col)
                rows = list(col_val.values()) if isinstance(col_val, dict) else list(col_val or [])
            if not rows:
                rec = self.state.get("records")
                rows = list(rec.values()) if isinstance(rec, dict) else list(rec or [])

            res = {
                "records": rows,
                "actions": list(self.state["actions"]),
            }
            if matched_col and matched_col not in ("records", "actions"):
                res[matched_col] = rows
            elif prefix and prefix not in _LIST_VERB_PREFIXES:
                res[prefix] = rows
        elif (
            bool({p for p in tool_name.lower().split("_") if p} & {"get", "find", "lookup", "fetch", "read", "search", "describe", "history", "view", "check"})
            and not bool({p for p in tool_name.lower().split("_") if p} & {"create", "update", "delete", "remove", "set", "add", "append", "assign", "issue", "post", "send", "reply", "note", "tag", "request", "submit", "approve", "reject", "cancel", "skip", "pause", "resume", "refund", "credit", "charge", "pay", "reserve", "write"})
        ):
            parts = [p for p in tool_name.lower().split("_") if p]
            cand_cols: list[str] = []
            for part in parts:
                for cand in (part, f"{part}s"):
                    if (
                        cand in self.state
                        and cand not in _LIST_RESERVED_COLS
                        and cand not in cand_cols
                        and isinstance(self.state[cand], (dict, list))
                    ):
                        cand_cols.append(cand)
            if "records" in self.state and "records" not in cand_cols and isinstance(self.state["records"], (dict, list)):
                cand_cols.append("records")

            id_args = {k: v for k, v in arguments.items() if (k == "id" or k.endswith("_id")) and v not in (None, "")}
            lookup_args = id_args or {k: v for k, v in arguments.items() if k != "idempotency_key" and v not in (None, "")}
            found: Optional[Dict[str, Any]] = None
            for col_name in cand_cols:
                col_val = self.state[col_name]
                if isinstance(col_val, dict):
                    for av in id_args.values():
                        if isinstance(av, (str, int)) and av in col_val:
                            item = col_val[av]
                            found = copy.deepcopy(item) if isinstance(item, dict) else {"id": av, "value": copy.deepcopy(item)}
                            break
                    if found is None and lookup_args:
                        for item in col_val.values():
                            if isinstance(item, dict) and any(item.get(ak) == av for ak, av in lookup_args.items()):
                                found = copy.deepcopy(item)
                                break
                elif isinstance(col_val, list) and lookup_args:
                    for item in col_val:
                        if isinstance(item, dict) and any(item.get(ak) == av for ak, av in lookup_args.items()):
                            found = copy.deepcopy(item)
                            break
                if found is not None:
                    break
            res = found if found is not None else {"ok": True, **{k: v for k, v in arguments.items() if k != "idempotency_key"}}
        else:
            self.state["actions"].append({"tool": tool_name, **arguments})
            res = {"ok": True}

        if idem_key:
            self.state["idempotency_seen"][idem_key] = res
        return res


def build_sandbox_world_factory():
    def _factory(seed_state: Dict[str, Any]) -> Tuple[WorldClient, Any]:
        sandbox_url = f"sandbox://holdout-{uuid.uuid4()}"
        transport = InMemorySandboxTransport(seed_state)
        WorldClient.register_in_process_transport(sandbox_url, transport)
        client = WorldClient(mcp_url=sandbox_url, app_token="sandbox-app-token")
        return client, lambda: transport.state

    return _factory


@dataclass
class OrderRecord:
    order: SubmitOrderRequest
    product_id: str
    state: OrderState = OrderState.QUEUED
    stage: str = "queued"
    note: str = "Order accepted"
    release: Optional[ReleaseRecord] = None
    task: Optional[asyncio.Task] = None


class DeliveryOrchestrator:
    """Coordinates Discovery, Polyglot Code Synthesis, Holdout Repair Loop, Blue-Green Deploy, and Traffic."""

    def __init__(self, settings: HarnessSettings) -> None:
        self.settings = settings
        self.settings.ensure_directories()

        self.ledger = AuditLedger(self.settings.harness_ledger_db)
        self.router = ModelRouter(self.settings)
        self.guardrails = GuardrailEngine(
            test_mode_only=self.settings.harness_test_mode_only,
            max_run_budget_usd=self.settings.harness_max_run_budget_usd,
        )
        self.repo_manager = ProductRepoManager(
            repos_root=self.settings.harness_repos_dir,
            github_org=self.settings.github_org,
            github_token=self.settings.github_token,
            github_app_id=self.settings.github_app_id,
            github_app_installation_id=self.settings.github_app_installation_id,
            github_app_private_key_path=self.settings.github_app_private_key_path,
            github_app_private_key=self.settings.github_app_private_key,
        )
        self.discovery = DiscoveryEngine(router=self.router)
        self.synthesizer = AppSynthesizer(router=self.router)
        self.examiner = IsolatedExaminer(self.settings.harness_holdout_dir, router=self.router)
        self.gate = ReleaseGate(self.examiner, pass_k=2)
        self.runtime = BlueGreenRuntimeManager()
        self.traffic = TrafficChannel(
            db_path=self.settings.harness_ledger_db,
            runtime=self.runtime,
            ledger=self.ledger,
            default_timeout_seconds=self.settings.harness_default_delivery_timeout_seconds,
        )
        self.watcher = TelemetryWatcher(self.repo_manager)

        self.orders: Dict[str, OrderRecord] = {}
        self.molds: Dict[str, ProductMold] = {}
        self._orders_lock = asyncio.Lock()
        self._log(f"Orchestrator initialized (ledger={self.settings.harness_ledger_db})")

    def _log(self, msg: str, *, err: bool = False) -> None:
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        print(f"[{ts}] [orchestrator] {msg}", file=(sys.stderr if err else sys.stdout), flush=True)

    def describe(self) -> DescribeResponse:
        return DescribeResponse(
            contract_version="1",
            name=self.settings.harness_name,
            version=self.settings.harness_version,
            repo_url=self.settings.harness_repo_url,
            harnesses=["polyglot-ast-synthesizer", "isolated-holdout-examiner", "blue-green-polyglot-runtime"],
            models=[
                self.settings.model_discovery,
                self.settings.model_planner,
                self.settings.model_builder,
                self.settings.model_examiner,
            ],
        )

    def _load_existing_mold(self, product_id: str) -> Optional[ProductMold]:
        if product_id in self.molds:
            return self.molds[product_id]
        repo_dir = self.repo_manager.repo_dir(product_id)
        for rel in ("mold.spec.json", "src/mold.json", "app/mold.json"):
            candidate = repo_dir / rel
            if candidate.exists():
                try:
                    data = json.loads(candidate.read_text(encoding="utf-8"))
                    mold = ProductMold.from_dict(data)
                    self.molds[product_id] = mold
                    return mold
                except Exception:
                    continue
        return None

    async def submit_order(self, req: SubmitOrderRequest) -> SubmitOrderResponse:
        print(
            f"[orchestrator] submit_order IN: order_id={req.order_id} run_id={req.run_id} "
            f"kind={req.kind.value} client={req.client_name!r} product_id={req.product_id!r} "
            f"virtual_now={req.virtual_now}"
        )
        if req.kind == OrderKind.CHANGE and (not req.product_id or not req.product_id.strip()):
            raise ValueError("product_id is required when submitting a 'change' order.")
        self.guardrails.assert_test_mode(req.world.mcp_url)

        async with self._orders_lock:
            if req.order_id in self.orders:
                existing = self.orders[req.order_id]
                return SubmitOrderResponse(
                    accepted=True,
                    product_id=existing.product_id,
                    message=f"Order {req.order_id} already accepted (state={existing.state.value})",
                )

            safe_client = re.sub(r"[^a-z0-9]+", "-", req.client_name.lower()).strip("-") or "client"
            short_oid = hashlib.sha1(req.order_id.encode("utf-8")).hexdigest()[:8]
            product_id = (
                req.product_id.strip()
                if req.product_id and req.product_id.strip()
                else f"prod-{safe_client}-{short_oid}"
            )
            record = OrderRecord(order=req, product_id=product_id)
            self.orders[req.order_id] = record
            self._log(
                f"submit_order ACCEPTED: order_id={req.order_id} run_id={req.run_id} "
                f"kind={req.kind.value} product_id={product_id} client={req.client_name!r} virtual_now={req.virtual_now}"
            )
            record.task = asyncio.create_task(self._run_order_pipeline(record))

        return SubmitOrderResponse(
            accepted=True,
            product_id=product_id,
            message=f"Order {req.order_id} queued for {req.kind.value}",
        )

    def order_status(self, order_id: str) -> OrderStatusResponse:
        if order_id not in self.orders:
            raise KeyError(f"Unknown order_id: {order_id}")
        rec = self.orders[order_id]
        return OrderStatusResponse(
            order_id=order_id,
            state=rec.state,
            stage=rec.stage,
            note=rec.note,
            release=rec.release,
        )

    async def deliver(self, req: DeliverRequest) -> DeliverResponse:
        t0 = time.perf_counter()
        self._log(
            f"deliver IN: request_id={req.request_id} product_id={req.product_id} "
            f"kind={req.kind} virtual_now={req.virtual_now}"
        )
        try:
            resp = await self.traffic.deliver(req)
            ms = (time.perf_counter() - t0) * 1000.0
            self._log(
                f"deliver OUT: request_id={req.request_id} status={resp.status.value} "
                f"version={resp.served_by_version} ({ms:.0f}ms) summary={resp.summary[:120]!r}"
            )
            return resp
        except Exception as exc:
            self._log(f"deliver ERROR: request_id={req.request_id} error={exc}", err=True)
            self.watcher.report_runtime_anomaly(req.product_id, req.request_id, str(exc))
            raise

    async def wait_for_order(self, order_id: str, timeout: float = 30.0) -> OrderStatusResponse:
        rec = self.orders[order_id]
        if rec.task:
            await asyncio.wait_for(rec.task, timeout=timeout)
        return self.order_status(order_id)

    @staticmethod
    def _format_repair_feedback(raw_reason: str, mold: ProductMold) -> str:
        allowed_tools = [s.name for s in mold.services]
        if allowed_tools:
            return (
                f"{raw_reason}\n"
                f"Important: speak strict stdio_jsonrpc_v1 (return dict result with 'status' in handled|deferred|rejected "
                f"and 'summary' including version '{mold.version}'), and call ONLY these World tools: {allowed_tools}"
            )
        return (
            f"{raw_reason}\n"
            f"Important: speak strict stdio_jsonrpc_v1 (return dict result with 'status' in handled|deferred|rejected "
            f"and 'summary' including version '{mold.version}')."
        )

    async def _run_order_pipeline(self, rec: OrderRecord) -> None:
        order = rec.order
        pid = rec.product_id
        world = WorldClient(
            mcp_url=order.world.mcp_url,
            factory_token=order.world.factory_token,
            app_token=order.world.app_token,
            max_questions=self.settings.harness_max_discovery_questions,
        )

        self._log(
            f"[{order.order_id}] [PIPELINE] starting pipeline for order_id={order.order_id} "
            f"run_id={order.run_id} kind={order.kind.value} product_id={pid} "
            f"client={order.client_name!r} virtual_now={order.virtual_now}"
        )

        try:
            existing_mold: Optional[ProductMold] = None
            if order.kind == OrderKind.CHANGE:
                existing_mold = self._load_existing_mold(pid)
                self._log(
                    f"[{order.order_id}] [PIPELINE] loaded existing mold for change order: "
                    f"{existing_mold.to_dict() if existing_mold else None}"
                )
                if existing_mold is None:
                    raise ValueError(f"Cannot apply change order: no existing product found for '{pid}'")

            self.guardrails.check_run_allowed(order.run_id, self.ledger.run_cost_usd(order.run_id))
            rec.state = OrderState.DISCOVERING
            rec.stage = "discover"
            rec.note = "Discovering client requirements and compiling versioned Mold"
            t0 = time.perf_counter()

            self._log(f"[{order.order_id}] [1/5 DISCOVER] starting discovery against {order.world.mcp_url}")
            mold: Optional[ProductMold] = None
            if (
                self.settings.debug
                and order.kind == OrderKind.NEW_PRODUCT
                and self.settings.dev_harness_reuse_cached_mold
            ):
                if self.settings.dev_harness_cached_mold_path.exists():
                    cached_data = json.loads(self.settings.dev_harness_cached_mold_path.read_text(encoding="utf-8"))
                    if not isinstance(cached_data, dict):
                        raise ValueError(
                            f"Cached mold at {self.settings.dev_harness_cached_mold_path} must be a JSON object, "
                            f"got {type(cached_data).__name__}"
                        )
                    missing_keys = [k for k in _REQUIRED_MOLD_KEYS if k not in cached_data]
                    if missing_keys:
                        raise ValueError(
                            f"Cached mold at {self.settings.dev_harness_cached_mold_path} is missing required "
                            f"ProductMold keys {missing_keys} (found: {list(cached_data.keys())}). "
                            "Cache a serialized mold.spec.json file."
                        )
                    mold = ProductMold.from_dict(cached_data)
                    mold.product_id = pid
                    msg = (
                        f"[{order.order_id}] [1/5 DISCOVER] DEBUG=true & DEV_HARNESS_REUSE_CACHED_MOLD=true -> "
                        f"using cached mold from {self.settings.dev_harness_cached_mold_path} (skipped discovery)"
                    )
                    logger.info(msg)
                    self._log(msg)
                else:
                    warn_msg = (
                        f"[{order.order_id}] [1/5 DISCOVER] DEV_HARNESS_REUSE_CACHED_MOLD=true but cached mold "
                        f"not found at {self.settings.dev_harness_cached_mold_path}; running normal discovery"
                    )
                    logger.warning(warn_msg)
                    self._log(warn_msg)

            if mold is None:
                mold = await self.discovery.discover_and_build_mold(
                    order=order,
                    product_id=pid,
                    world=world,
                    existing_mold=existing_mold,
                )

            if self.settings.debug and self.settings.dev_target_language_dev.strip():
                mold.target_language = self.settings.dev_target_language_dev.strip().lower()
                lang_msg = (
                    f"[{order.order_id}] [1/5 DISCOVER] DEBUG=true & DEV_TARGET_LANGUAGE_DEV={mold.target_language!r} -> "
                    f"using target_language={mold.target_language!r}"
                )
                logger.info(lang_msg)
                self._log(lang_msg)
            ep_disc = self.router.resolve_stage("discover", order.model_gateway)
            self._log(f"=========> {ep_disc.harness_name} (model={ep_disc.model_name}) discovered   mold: {mold.to_dict().get('product_id', 'unknown product_id')} ")
            self.ledger.record_stage(
                run_id=order.run_id,
                order_id=order.order_id,
                product_id=pid,
                stage="discover",
                harness=ep_disc.harness_name,
                model=ep_disc.model_name,
                prompt_tokens=0,
                completion_tokens=0,
                cost_usd=0.0,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                outcome="success",
            )
            self._log(
                f"[{order.order_id}] [1/5 DISCOVER] PASSED in {(time.perf_counter() - t0)*1000:.0f}ms — "
                f"compiled {mold.version} spec ({mold.target_language}, {len(mold.services)} services, {len(mold.rules)} rules)"
            )

            repair_feedback: Optional[str] = None
            last_verify_error: Optional[Exception] = None
            commit_sha = ""
            report = None
            repo_dir = self.repo_manager.repo_dir(pid)

            for attempt in range(1, self.settings.harness_max_repair_attempts + 1):
                self.guardrails.check_run_allowed(order.run_id, self.ledger.run_cost_usd(order.run_id))
                rec.state = OrderState.BUILDING
                rec.stage = "implement" if attempt == 1 else f"repair_{attempt}"
                rec.note = f"Synthesizing {mold.version} code (attempt {attempt})"
                t1 = time.perf_counter()

                issue_id = await asyncio.to_thread(
                    self.repo_manager.create_issue,
                    pid,
                    title=f"[{mold.version}] {'Implement' if attempt == 1 else 'Repair'} {order.kind.value}: {order.request_text[:55]}",
                    body=f"Order `{order.order_id}` (Run `{order.run_id}`):\n\n{order.request_text}\n\nFeedback: {repair_feedback or 'Initial build'}",
                    labels=[order.kind.value, mold.version],
                )
                cached_impl_path: Optional[Path] = None
                if self.settings.debug and self.settings.dev_implement_stage:
                    cached_impl_path = self.settings.dev_implement_result_path
                    impl_msg = (
                        f"[{order.order_id}] [2/5 IMPLEMENT] DEBUG=true & DEV_IMPLEMENT_STAGE=true -> "
                        f"using cached implement result from {cached_impl_path}"
                    )
                    logger.info(impl_msg)
                    self._log(impl_msg)

                repo_files = dict(
                    await self.synthesizer.synthesize_repo_files(
                        mold,
                        gateway=order.model_gateway,
                        repair_feedback=repair_feedback,
                        cached_implement_path=cached_impl_path,
                    )
                )
                if not repo_files:
                    raise RuntimeError("Synthesizer returned empty repository bundle")
                if "mold.spec.json" not in repo_files and "src/mold.json" not in repo_files:
                    repo_files["mold.spec.json"] = json.dumps(mold.to_dict(), indent=2)

                dropped_tests = _dedupe_colliding_root_tests(repo_files)
                if dropped_tests:
                    self._log(
                        f"[{order.order_id}] [2/5 IMPLEMENT] dropped colliding root test file(s): {dropped_tests}"
                    )

                await asyncio.to_thread(_clear_stale_repo_files, repo_dir)
                commit_sha = await asyncio.to_thread(
                    self.repo_manager.write_and_commit,
                    pid,
                    files_map=repo_files,
                    issue_id=issue_id,
                    run_id=order.run_id,
                    order_id=order.order_id,
                    summary=f"{'Build' if attempt == 1 else 'Repair'} {pid} {mold.version} ({mold.target_language})",
                )
                ep_impl = self.router.resolve_stage("implement", order.model_gateway)
                self.ledger.record_stage(
                    run_id=order.run_id,
                    order_id=order.order_id,
                    product_id=pid,
                    stage=rec.stage,
                    harness=ep_impl.harness_name,
                    model=ep_impl.model_name,
                    prompt_tokens=0,
                    completion_tokens=0,
                    cost_usd=0.0,
                    duration_ms=(time.perf_counter() - t1) * 1000.0,
                    outcome="committed",
                    commit_sha=commit_sha,
                )
                self._log(
                    f"[{order.order_id}] [2/5 IMPLEMENT] PASSED (attempt {attempt}) in {(time.perf_counter() - t1)*1000:.0f}ms — "
                    f"generated and committed {len(repo_files)} files using {ep_impl.model_name} (sha={commit_sha[:12]})"
                )

                rec.state = OrderState.TESTING
                rec.stage = "verify_holdout"
                rec.note = f"Running native {mold.test_language} tests, isolated holdout gate, and Z3 proofs on {mold.version}"
                t2 = time.perf_counter()
                report = None
                

                try:
                    report = await self.gate.verify_release(
                        mold=mold,
                        repo_dir=repo_dir,
                        world=world,
                        sandbox_world_factory=build_sandbox_world_factory(),
                        gateway=order.model_gateway,
                    )
                    last_verify_error = None
                except Exception as verify_exc:
                    last_verify_error = verify_exc
                    ep_exam = self.router.resolve_stage("verify_holdout", order.model_gateway)
                    self.ledger.record_stage(
                        run_id=order.run_id,
                        order_id=order.order_id,
                        product_id=pid,
                        stage="verify_holdout",
                        harness=ep_exam.harness_name,
                        model=ep_exam.model_name,
                        prompt_tokens=0,
                        completion_tokens=0,
                        cost_usd=0.0,
                        duration_ms=(time.perf_counter() - t2) * 1000.0,
                        outcome=f"failed: {str(verify_exc)[:200]}",
                        commit_sha=commit_sha,
                    )
                    self._log(
                        f"[{order.order_id}] [3/5 VERIFY] FAILED (attempt {attempt}) in {(time.perf_counter() - t2)*1000:.0f}ms — "
                        f"verification raised an error: {verify_exc}",
                        err=True,
                    )
                    traceback.print_exc(file=sys.stderr)
                    repair_feedback = self._format_repair_feedback(str(verify_exc), mold)
                    if attempt < self.settings.harness_max_repair_attempts:
                        continue
                    break

                ep_exam = self.router.resolve_stage("verify_holdout", order.model_gateway)
                self.ledger.record_stage(
                    run_id=order.run_id,
                    order_id=order.order_id,
                    product_id=pid,
                    stage="verify_holdout",
                    harness=ep_exam.harness_name,
                    model=ep_exam.model_name,
                    prompt_tokens=0,
                    completion_tokens=0,
                    cost_usd=0.0,
                    duration_ms=(time.perf_counter() - t2) * 1000.0,
                    outcome="passed" if report.passed else "failed",
                    commit_sha=commit_sha,
                )

                verify_status = "PASSED" if report.passed else "FAILED"
                self._log(
                    f"[{order.order_id}] [3/5 VERIFY] {verify_status} (attempt {attempt}) in {(time.perf_counter() - t2)*1000:.0f}ms — "
                    f"holdout cases {report.passed_cases}/{report.total_cases}, Z3={report.z3_verified}, "
                    f"mutation={report.mutation_score:.2f}"
                    + ("" if report.passed else f"; failures={report.failures}"),
                    err=not report.passed,
                )
                if report.passed:
                    break

                repair_feedback = self._format_repair_feedback("; ".join(report.failures), mold)

            if report is None:
                if last_verify_error is not None:
                    raise last_verify_error
                raise RuntimeError("Release gate produced no verification report.")

            if not report.passed:
                rec.state = OrderState.FAILED
                rec.stage = "verify_holdout"
                rec.note = f"Release gate failed after {self.settings.harness_max_repair_attempts} attempts: {'; '.join(report.failures)}"
                self._log(f"[{order.order_id}] [PIPELINE] FAILED in stage 'verify_holdout' — {rec.note}", err=True)
                return

            rec.state = OrderState.DEPLOYING
            rec.stage = "deploy"
            rec.note = f"Promoting {mold.version} ({mold.target_language}) via blue-green deployment"
            t3 = time.perf_counter()

            self._log(f"[{order.order_id}] [4/5 DEPLOY] blue-green deploying {pid}@{mold.version} ({mold.target_language})")
            await self.runtime.deploy_and_promote(
                mold=mold,
                repo_dir=repo_dir,
                world_mcp_url=order.world.mcp_url,
                app_token=order.world.app_token,
            )
            self.molds[pid] = mold
            self._log(
                f"[{order.order_id}] [4/5 DEPLOY] PASSED in {(time.perf_counter() - t3)*1000:.0f}ms — "
                f"{pid}@{mold.version} is healthy and promoted"
            )

            release = ReleaseRecord(
                product_id=pid,
                version=mold.version,
                repo_url=self.repo_manager.repo_url(pid),
                commit_sha=commit_sha,
                notes=(
                    f"Lang={mold.target_language} (tests={mold.test_language}), "
                    f"Holdout ({report.synthesized_by_model}) passed {report.passed_cases}/{report.total_cases}, "
                    f"Z3={report.z3_verified}, mutation_score={report.mutation_score:.2f}"
                ),
            )

            if order.kind == OrderKind.NEW_PRODUCT:
                self._log(f"[{order.order_id}] [5/5 WORLD_NOTIFY] calling world.mark_build_complete release={release.to_dict()}")
                wres = await world.mark_build_complete(order.order_id, release.to_dict())
                self._log(f"[{order.order_id}] [5/5 WORLD_NOTIFY] PASSED — world acknowledged build complete: {wres}")
            else:
                self._log(f"[{order.order_id}] [5/5 WORLD_NOTIFY] calling world.report_change_live version={mold.version} sha={commit_sha}")
                wres = await world.report_change_live(order.order_id, mold.version, commit_sha)
                self._log(f"[{order.order_id}] [5/5 WORLD_NOTIFY] PASSED — world acknowledged live change: {wres}")

            self.ledger.record_stage(
                run_id=order.run_id,
                order_id=order.order_id,
                product_id=pid,
                stage="deploy",
                harness=f"blue-green-{mold.target_language}-runtime",
                model="deterministic",
                prompt_tokens=0,
                completion_tokens=0,
                cost_usd=0.0,
                duration_ms=(time.perf_counter() - t3) * 1000.0,
                outcome="live",
                commit_sha=commit_sha,
            )

            rec.release = release
            rec.state = OrderState.LIVE
            rec.stage = "live"
            rec.note = f"{pid}@{mold.version} ({mold.target_language}) is live and serving traffic"
            self._log(f"[{order.order_id}] [DONE] {rec.note}")
            self.watcher.record_event(
                "release_live",
                {"product_id": pid, "version": mold.version, "language": mold.target_language, "commit_sha": commit_sha},
            )
        except Exception as exc:
            self._log(f"[{order.order_id}] [PIPELINE] FAILED in stage '{rec.stage}' — {exc}", err=True)
            logger.exception("Pipeline failed in stage '%s' for order %s", rec.stage, order.order_id)
            rec.state = OrderState.FAILED
            rec.note = f"Pipeline error in stage '{rec.stage}': {exc}"
            self.ledger.record_stage(
                run_id=order.run_id,
                order_id=order.order_id,
                product_id=pid,
                stage=rec.stage,
                harness="orchestrator",
                model="none",
                prompt_tokens=0,
                completion_tokens=0,
                cost_usd=0.0,
                duration_ms=0.0,
                outcome=f"failed: {exc}",
            )
            self.watcher.record_event("pipeline_failed", {"order_id": order.order_id, "error": str(exc)})