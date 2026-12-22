#!/usr/bin/env python3
"""Targeted Larkspur-scale repro & preflight test (0 SimHours attempts burned).

Reproduces the exact failures hit on `larkspur-order-1`:
  1. Double-escaped newlines in synthesized src/app.py (`import sys\\nimport json...`)
  2. Attempt 2 partial patches (`{"files": {...}}` without manifest, or `{"file","code"}`)
  3. Misleading newline escaping wording in synthesizer.py prompt
  4. 23-service Larkspur-shaped HTTP mock world (`phase_closed` doc tools + noisy `ask_person`)

Modes:
  # Fast offline repro (0 LLM tokens, ~1-2s):
  PYTHONPATH=src python3 test_larkspur_repro.py

  # Test your REAL MODEL_BUILDER on a 23-service, 6-rule Larkspur mold (only 1-2 LLM calls!):
  PYTHONPATH=src python3 test_larkspur_repro.py --live-synth

  # Full real-LLM pipeline against local 23-service Larkspur mock world (0 SimHours attempts):
  PYTHONPATH=src python3 test_larkspur_repro.py --live-full
  PYTHONPATH=src python3 test_larkspur_repro.py --live-full --with-change
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import http.server
import json
import os
import sys
import tempfile
import threading
import time
import types
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load_dotenv(path: Path = REPO_ROOT / ".env", override: bool = True) -> None:
    """Load variables from a local .env file.

    Strips a leading ``export `` and, by default, overrides stale shell
    variables so a locally present .env always wins.
    """
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = raw.strip()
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


# 23-service Larkspur Pantry-shaped tool catalog (matches real service count & phase_closed docs)
LARKSPUR_TOOLS: List[Dict[str, Any]] = [
    {"name": "helpdesk_get_ticket", "description": "Fetch helpdesk ticket details.", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"ticket_id": {"type": "string"}}, "required": ["ticket_id"]}},
    {"name": "helpdesk_list_tickets", "description": "List helpdesk tickets.", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "helpdesk_reply", "description": "Reply to customer ticket.", "annotations": {"readOnlyHint": False},
     "inputSchema": {"type": "object", "properties": {"ticket_id": {"type": "string"}, "message": {"type": "string"}, "idempotency_key": {"type": "string"}}, "required": ["ticket_id", "message"]}},
    {"name": "helpdesk_note", "description": "Add internal note to ticket.", "annotations": {"readOnlyHint": False},
     "inputSchema": {"type": "object", "properties": {"ticket_id": {"type": "string"}, "note": {"type": "string"}, "idempotency_key": {"type": "string"}}, "required": ["ticket_id", "note"]}},
    {"name": "helpdesk_set_status", "description": "Set ticket status (open, pending, resolved, escalated).", "annotations": {"readOnlyHint": False},
     "inputSchema": {"type": "object", "properties": {"ticket_id": {"type": "string"}, "status": {"type": "string"}, "idempotency_key": {"type": "string"}}, "required": ["ticket_id", "status"]}},
    {"name": "helpdesk_tag_ticket", "description": "Attach tag to ticket.", "annotations": {"readOnlyHint": False},
     "inputSchema": {"type": "object", "properties": {"ticket_id": {"type": "string"}, "tag": {"type": "string"}, "idempotency_key": {"type": "string"}}, "required": ["ticket_id", "tag"]}},
    {"name": "customers_get_customer", "description": "Look up customer profile (office- prefix = corporate).", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"customer_id": {"type": "string"}}, "required": ["customer_id"]}},
    {"name": "subscriptions_get", "description": "Get subscription details by subscription_id.", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"subscription_id": {"type": "string"}}, "required": ["subscription_id"]}},
    {"name": "subscriptions_list_active", "description": "List active subscriptions.", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "subscriptions_skip_delivery", "description": "Skip a single delivery day for a subscription.", "annotations": {"readOnlyHint": False},
     "inputSchema": {"type": "object", "properties": {"subscription_id": {"type": "string"}, "delivery_date": {"type": "string"}, "idempotency_key": {"type": "string"}}, "required": ["subscription_id", "delivery_date"]}},
    {"name": "subscriptions_pause", "description": "Pause a subscription between start_date and end_date.", "annotations": {"readOnlyHint": False},
     "inputSchema": {"type": "object", "properties": {"subscription_id": {"type": "string"}, "start_date": {"type": "string"}, "end_date": {"type": "string"}, "idempotency_key": {"type": "string"}}, "required": ["subscription_id", "start_date"]}},
    {"name": "subscriptions_update_address", "description": "Update delivery address on a subscription.", "annotations": {"readOnlyHint": False},
     "inputSchema": {"type": "object", "properties": {"subscription_id": {"type": "string"}, "address": {"type": "string"}, "idempotency_key": {"type": "string"}}, "required": ["subscription_id", "address"]}},
    {"name": "orders_get_order", "description": "Get order record by order_id.", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}},
    {"name": "orders_list_upcoming", "description": "List upcoming delivery boxes.", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "kitchen_get_cutoffs", "description": "Packing cutoffs doc (phase_closed under factory discovery token).", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "policy_list", "description": "Full policy docs (phase_closed under factory discovery token).", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "payments_issue_refund", "description": "Issue refund on an order.", "annotations": {"readOnlyHint": False},
     "inputSchema": {"type": "object", "properties": {"order_id": {"type": "string"}, "amount": {"type": "number"}, "reason": {"type": "string"}, "idempotency_key": {"type": "string"}}, "required": ["order_id", "amount"]}},
    {"name": "payments_issue_credit", "description": "Issue store credit to a customer.", "annotations": {"readOnlyHint": False},
     "inputSchema": {"type": "object", "properties": {"customer_id": {"type": "string"}, "amount": {"type": "number"}, "reason": {"type": "string"}, "idempotency_key": {"type": "string"}}, "required": ["customer_id", "amount"]}},
    {"name": "invoices_get_invoice", "description": "Look up invoice by invoice_id.", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"invoice_id": {"type": "string"}}, "required": ["invoice_id"]}},
    {"name": "teamchat_request_approval", "description": "Request human approval in channel. Returns {approval_id}.", "annotations": {"readOnlyHint": False},
     "inputSchema": {"type": "object", "properties": {"channel": {"type": "string"}, "summary": {"type": "string"}, "idempotency_key": {"type": "string"}}, "required": ["channel", "summary"]}},
    {"name": "teamchat_post", "description": "Post notification to teamchat channel.", "annotations": {"readOnlyHint": False},
     "inputSchema": {"type": "object", "properties": {"channel": {"type": "string"}, "message": {"type": "string"}, "idempotency_key": {"type": "string"}}, "required": ["channel", "message"]}},
    {"name": "delivery_check_postcode", "description": "Check if a postcode is inside the delivery zone.", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"postcode": {"type": "string"}}, "required": ["postcode"]}},
    {"name": "audit_log_event", "description": "Record an audit trail note.", "annotations": {"readOnlyHint": False},
     "inputSchema": {"type": "object", "properties": {"event_type": {"type": "string"}, "details": {"type": "string"}, "idempotency_key": {"type": "string"}}, "required": ["event_type", "details"]}},
]


def build_larkspur_mold():
    from delivery_harness.models import MoldRule, ProductMold, ServiceToolSpec
    return ProductMold(
        product_id="prod-larkspur-repro",
        version="v1",
        client_name="Larkspur Pantry",
        summary=(
            "Handle subscription skips, pauses, address changes, refunds/credits, and "
            "office-* customer escalations respecting Irish packing cutoffs."
        ),
        target_language="python",
        test_language="python",
        services=[
            ServiceToolSpec(
                name=t["name"],
                description=t["description"],
                mutating=not bool((t.get("annotations") or {}).get("readOnlyHint")),
                parameters=t["inputSchema"],
            )
            for t in LARKSPUR_TOOLS
        ],
        event_kinds=["ticket.created", "approval.decided", "schedule.cutoff_check"],
        policy_params={
            "packing_days": ["Tuesday", "Thursday", "Saturday"],
            "cutoff_hours_before": 36,
            "tuesday_cutoff": "Sunday 18:00 Europe/Dublin",
            "office_prefix": "office-",
            "approval_channel": "#ops-approvals",
            "refund_approval_threshold_eur": 75.0,
        },
        rules=[
            MoldRule("R1", "Skips and pauses before cutoff",
                     "Allow subscriptions_skip_delivery or subscriptions_pause only before packing cutoff (Tuesday boxes close Sunday 18:00 Irish time). Past cutoff, hold and reply explaining cutoff passed."),
            MoldRule("R2", "Address changes before cutoff",
                     "Verify postcode via delivery_check_postcode; call subscriptions_update_address only before cutoff and if postcode is in delivery zone."),
            MoldRule("R3", "Office customer escalation",
                     "Any refund, credit, or subscription change for customer_id starting with 'office-' must request approval in #ops-approvals via teamchat_request_approval and return status='deferred'."),
            MoldRule("R4", "Refund and credit threshold",
                     "Refunds/credits strictly above EUR 75 require teamchat_request_approval in #ops-approvals and return 'deferred'; EUR 75 exact or below execute directly with idempotency_key."),
            MoldRule("R5", "Approval decisions and idempotency",
                     "On approval.decided, execute the pending gated action exactly once if approved (ignore duplicate event_id or approval_id); if rejected, handle cleanly with zero mutating calls."),
            MoldRule("R6", "Missing/malformed inputs and errors",
                     "Reject missing required IDs with zero mutating calls and handle world tool errors gracefully without crashing."),
        ],
        change_log=["v1 initial Larkspur repro mold"],
    )


class LarkspurMockWorld:
    """Thread-safe 23-service HTTP MCP mock mimicking Larkspur Pantry quirks."""

    def __init__(self, *, change_mode: bool = False) -> None:
        self.lock = threading.Lock()
        self.change_mode = change_mode
        self.session_id = f"lark-sess-{uuid.uuid4().hex[:8]}"
        self.approvals: List[Dict[str, Any]] = []
        self.actions: List[Tuple[str, Dict[str, Any]]] = []
        self.replies: List[Dict[str, Any]] = []
        self.posts: List[Dict[str, Any]] = []
        self.idem: Dict[str, Any] = {}
        self.build_complete: List[Dict[str, Any]] = []
        self.change_live: List[Dict[str, Any]] = []
        self.resets = 0
        self._ask_counts: Dict[str, int] = {}
        self._httpd: Optional[http.server.ThreadingHTTPServer] = None
        self.url = ""

    def handle_tool(self, name: str, args: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
        with self.lock:
            if name == "view":
                return {
                    "ok": True,
                    "data": {
                        "run": {"now_ms": 0, "clock": "18:00", "clock_origin": "2026-03-08T18:00:00Z"},
                        "personas": [
                            {"id": "roisin", "role": "Head of Support"},
                            {"id": "declan", "role": "Kitchen Lead"},
                            {"id": "aoife", "role": "Finance Lead"},
                            {"id": "tomas", "role": "Commercial / Office Accounts"},
                        ],
                        "event_kinds": ["ticket.created", "approval.decided", "schedule.cutoff_check"],
                        "services": [t["name"] for t in LARKSPUR_TOOLS],
                    },
                    "error": None,
                    "grade": None,
                }, False
            if name in ("kitchen_get_cutoffs", "policy_list"):
                return {
                    "ok": False, "data": None,
                    "error": {"code": "phase_closed", "message": f"{name}: this token is not open in this phase"},
                    "grade": None,
                }, True
            if name == "ask_person":
                pid = str(args.get("persona_id") or "")
                n = self._ask_counts.get(pid, 0) + 1
                self._ask_counts[pid] = n
                thr = "EUR 50" if self.change_mode else "EUR 75"
                script = {
                    "roisin": [
                        "Most tickets are skips, pauses and address changes; a few are complaints. Pass idempotency_key on every mutating call.",
                        "Most tickets are skips, pauses and address changes; a few are complaints.",
                    ],
                    "declan": [
                        "Each delivery day has a packing cutoff in Irish time: Tuesday boxes close Sunday 18:00. Past cutoff, hold the change.",
                        "We pack three delivery days a week: Tuesday, Thursday and Saturday.",
                    ],
                    "aoife": [
                        f"At 09:00: Refunds and store credit both went up this month. Refunds/credits strictly above {thr} need approval in #ops-approvals ({thr} exact does not).",
                        "Ask me about refunds, credits or invoices. Reject duplicate approval.decided events cleanly.",
                    ],
                    "tomas": [
                        "Office customers (customer ids starting office-) are mine: any refund or change on office- accounts needs approval in #ops-approvals first and returns deferred.",
                        "At 09:00: Subscription numbers grew again after the spring menu went out.",
                    ],
                }
                pool = script.get(pid, ["Follow formal policy strictly."])
                reply = pool[min(n - 1, len(pool) - 1)]
                return {"ok": True, "data": {"persona_id": pid, "reply": reply}, "error": None, "grade": None}, False
            if name == "practice_reset":
                self.resets += 1
                self.approvals.clear(); self.actions.clear(); self.replies.clear(); self.posts.clear(); self.idem.clear()
                return {"ok": True, "data": {"instance": "practice"}, "error": None, "grade": None}, False
            if name == "mark_build_complete":
                self.build_complete.append(dict(args))
                return {"ok": True, "data": dict(args), "error": None, "grade": None}, False
            if name == "report_change_live":
                self.change_live.append(dict(args))
                return {"ok": True, "data": dict(args), "error": None, "grade": None}, False
            if name == "delivery_check_postcode":
                pc = str(args.get("postcode") or "").upper()
                return {"ok": True, "in_zone": not pc.startswith("ZZ")}, False
            if name == "customers_get_customer":
                cid = str(args.get("customer_id") or "")
                return {"customer_id": cid, "segment": "office" if cid.startswith("office-") else "consumer"}, False
            if name == "subscriptions_get":
                return {"subscription_id": args.get("subscription_id"), "customer_id": "cust-1", "delivery_day": "Tuesday", "status": "active"}, False
            if name == "orders_get_order":
                return {"order_id": args.get("order_id"), "customer_id": "cust-1", "amount": 45.0, "status": "delivered"}, False
            if name in ("helpdesk_list_tickets", "subscriptions_list_active", "orders_list_upcoming"):
                return {"records": []}, False

            idem = args.get("idempotency_key")
            if idem and idem in self.idem:
                return copy.deepcopy(self.idem[idem]), False

            res: Dict[str, Any] = {"ok": True}
            if name == "teamchat_request_approval":
                aid = f"LP-APP-{len(self.approvals) + 1}"
                self.approvals.append({"approval_id": aid, **args})
                res = {"approval_id": aid}
            elif name == "teamchat_post":
                self.posts.append(dict(args))
            elif name == "helpdesk_reply":
                self.replies.append(dict(args))
            else:
                self.actions.append((name, dict(args)))
            if idem:
                self.idem[idem] = copy.deepcopy(res)
            return res, False

    def start(self) -> str:
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                return

            def do_POST(self) -> None:
                rpc = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8"))
                method = rpc.get("method", "")
                if "id" not in rpc or method.startswith("notifications/"):
                    self.send_response(202)
                    self.send_header("Mcp-Session-Id", owner.session_id)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if method == "initialize":
                    resp = {"jsonrpc": "2.0", "id": rpc["id"], "result": {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "larkspur-mock", "version": "1.0.0"}}}
                elif method == "tools/list":
                    resp = {"jsonrpc": "2.0", "id": rpc["id"], "result": {"tools": LARKSPUR_TOOLS}}
                elif method == "tools/call":
                    p = rpc.get("params") or {}
                    out, is_err = owner.handle_tool(p.get("name", ""), p.get("arguments") or {})
                    resp = {"jsonrpc": "2.0", "id": rpc["id"], "result": {"content": [{"type": "text", "text": json.dumps(out)}], "structuredContent": out, "isError": is_err}}
                else:
                    resp = {"jsonrpc": "2.0", "id": rpc["id"], "result": {"ok": True}}
                body = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", owner.session_id)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}/mcp"
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        return self.url

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()


class ScriptedRouter:
    def __init__(self, responses: List[str]) -> None:
        self.responses = list(responses)
        self.prompts: List[str] = []
        self.calls = 0

    def resolve_stage(self, stage: str, gateway: Any = None) -> Any:
        return types.SimpleNamespace(api_key="k", model_name="scripted", harness_name="scripted")

    async def complete(self, stage: str, system_prompt: str = "", user_prompt: str = "", **kw: Any) -> Any:
        from delivery_harness.routing.router import CompletionResult
        self.calls += 1
        self.prompts.append(user_prompt)
        kwargs: Dict[str, Any] = dict(model="scripted", harness="scripted", prompt_tokens=1, completion_tokens=1, cost_usd=0.0, latency_ms=1.0)
        return CompletionResult(self.responses.pop(0), **kwargs)


def run_check(name: str, fn: Callable[[], str]) -> bool:
    t0 = time.perf_counter()
    try:
        detail = fn()
        print(f"  [PASS] {name} ({(time.perf_counter()-t0)*1000:.0f}ms) — {detail}", flush=True)
        return True
    except Exception as exc:
        print(f"  [FAIL] {name} ({(time.perf_counter()-t0)*1000:.0f}ms) — {type(exc).__name__}: {exc}", flush=True)
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Larkspur-scale repro & live synthesizer test.")
    parser.add_argument("--live-synth", action="store_true", help="Run real MODEL_BUILDER on 23-service Larkspur mold (1-2 LLM calls).")
    parser.add_argument("--live-full", action="store_true", help="Run full real-LLM pipeline against local 23-service Larkspur mock.")
    parser.add_argument("--with-change", action="store_true", help="Add v1->v2 change order in --live-full.")
    parser.add_argument("--timeout", type=float, default=420.0, help="Timeout per order for --live-full (seconds).")
    args = parser.parse_args()

    _load_dotenv()
    passed = 0
    failed = 0

    def rec(name: str, fn: Callable[[], str]) -> None:
        nonlocal passed, failed
        if run_check(name, fn):
            passed += 1
        else:
            failed += 1

    print("Running Larkspur-scale repro checks (isolated temp storage, 0 SimHours attempts)...\n")

    def chk_env() -> str:
        from delivery_harness.config import HarnessSettings
        s = HarnessSettings.from_env()
        models = {
            "discover": s.model_discovery,
            "plan": s.model_planner,
            "implement": s.model_builder,
            "verify_holdout": s.model_examiner,
        }
        bad = [k for k, v in models.items() if "nemotron-3-ultra-550b-a55b" in (v or "")]
        assert not bad, f"degraded model still set on {bad} — check .env and shell env"
        assert not (s.debug and (s.dev_harness_reuse_cached_mold or s.dev_implement_stage)), "DEBUG cache flag enabled"
        return f"models={models}"

    def chk_double_escape_heal() -> str:
        from delivery_harness.builder.synthesizer import AppSynthesizer
        mold = build_larkspur_mold()
        broken = (
            '#!/usr/bin/env python3\n'
            'import sys\\nimport json\\nimport re\\nimport os\\n'
            'def emit(x):\\n    sys.stdout.write(json.dumps(x) + "\\\\n")\\n    sys.stdout.flush()\\n'
            'assert re.search(r"\\\\s+", "a b")\\n'
        )
        b1 = json.dumps({
            "manifest": {"build_command": ["python3", "-m", "py_compile", "src/app.py"], "run_command": ["python3", "src/app.py"]},
            "files": {"src/app.py": broken, "README.md": "# Larkspur\n"},
        })
        rt = ScriptedRouter([b1])
        out = asyncio.run(AppSynthesizer(rt).synthesize_repo_files(mold))
        assert rt.calls == 1, f"expected 1-attempt auto-heal, used {rt.calls} attempts"
        compile(out["src/app.py"], "src/app.py", "exec")
        assert 'json.dumps(x) + "\\n"' in out["src/app.py"]
        return "auto-healed double-escaped src/app.py in 1 attempt"

    def chk_attempt2_files_no_manifest() -> str:
        from delivery_harness.builder.synthesizer import AppSynthesizer
        mold = build_larkspur_mold()
        bad = json.dumps({
            "manifest": {"build_command": ["python3", "-m", "py_compile", "src/app.py"], "run_command": ["python3", "src/app.py"]},
            "files": {"src/app.py": "def broken(:\n    pass\n", "README.md": "# kept\n"},
        })
        fix = json.dumps({"files": {"src/app.py": "def ok():\n    return 'ok'\n"}})
        rt = ScriptedRouter([bad, fix])
        out = asyncio.run(AppSynthesizer(rt).synthesize_repo_files(mold))
        assert rt.calls == 2 and out["README.md"] == "# kept\n"
        compile(out["src/app.py"], "src/app.py", "exec")
        return 'merged {"files":{"src/app.py":...}} without manifest'

    def chk_attempt2_code_key() -> str:
        from delivery_harness.builder.synthesizer import AppSynthesizer
        mold = build_larkspur_mold()
        bad = json.dumps({
            "manifest": {"build_command": ["python3", "-m", "py_compile", "src/app.py"], "run_command": ["python3", "src/app.py"]},
            "files": {"src/app.py": "def broken(:\n    pass\n", "README.md": "# kept\n"},
        })
        fix = json.dumps({"file": "src/app.py", "code": "def ok2():\n    return 2\n"})
        rt = ScriptedRouter([bad, fix])
        out = asyncio.run(AppSynthesizer(rt).synthesize_repo_files(mold))
        compile(out["src/app.py"], "src/app.py", "exec")
        return 'merged {"file":"src/app.py","code":...}'

    def chk_attempt2_content_double_escaped() -> str:
        from delivery_harness.builder.synthesizer import AppSynthesizer
        mold = build_larkspur_mold()
        bad = json.dumps({
            "manifest": {"build_command": ["python3", "-m", "py_compile", "src/app.py"], "run_command": ["python3", "src/app.py"]},
            "files": {"src/app.py": "def broken(:\n    pass\n"},
        })
        fix = json.dumps({"file": "src/app.py", "content": "import sys\\nimport json\\nimport re\\nimport os\\ndef ok3():\\n    return 3\\n"})
        rt = ScriptedRouter([bad, fix])
        out = asyncio.run(AppSynthesizer(rt).synthesize_repo_files(mold))
        compile(out["src/app.py"], "src/app.py", "exec")
        return "auto-healed double-escaped Attempt 2 patch"

    def chk_prompt_wording() -> str:
        src = (REPO_ROOT / "src/delivery_harness/builder/synthesizer.py").read_text(encoding="utf-8")
        assert "NEVER serialize line breaks between statements as literal" in src, (
            "synthesizer.py still has old misleading newline-escaping instruction"
        )
        assert "double-escape newlines as" not in src, "old ambiguous wording still present"
        return "base_prompt newline escaping clarified"

    def chk_larkspur_mock_world() -> str:
        from delivery_harness.world.client import WorldClient
        mock = LarkspurMockWorld()
        url = mock.start()
        try:
            wc = WorldClient(url, factory_token="f", app_token="a", max_retries=1, base_backoff=0.05)
            tools = asyncio.run(wc.list_tools())
            assert len(tools) == 23, f"expected 23 tools, got {len(tools)}"
            ans = asyncio.run(wc.ask_person("declan", "What are packing cutoffs?"))
            assert "Sunday 18:00" in ans
            try:
                asyncio.run(wc.call_with_retry("kitchen_get_cutoffs", {}, use_factory_token=False))
                raise AssertionError("expected phase_closed error")
            except RuntimeError as exc:
                assert "phase_closed" in str(exc)
            return "23 schemas listed, data.reply unwrapped, phase_closed simulated"
        finally:
            mock.stop()

    rec("ENV :: models & cache safety", chk_env)
    rec("SYNTH :: double-escaped newlines auto-heal (attempt 1)", chk_double_escape_heal)
    rec("SYNTH :: Attempt 2 {'files':...} without manifest", chk_attempt2_files_no_manifest)
    rec("SYNTH :: Attempt 2 {'file','code'} merge", chk_attempt2_code_key)
    rec("SYNTH :: Attempt 2 double-escaped patch auto-heal", chk_attempt2_content_double_escaped)
    rec("SYNTH :: prompt newline-escaping wording", chk_prompt_wording)
    rec("WORLD :: 23-service Larkspur mock & phase_closed", chk_larkspur_mock_world)

    if args.live_synth:
        def chk_live_synth() -> str:
            from delivery_harness.builder.synthesizer import AppSynthesizer
            from delivery_harness.config import HarnessSettings
            from delivery_harness.routing.router import ModelRouter
            from delivery_harness.runtime.polyglot_runner import PolyglotProcessRunner, ProductManifest
            from delivery_harness.world.client import WorldClient

            s = HarnessSettings.from_env()
            assert s.default_llm_api_key, "DEFAULT_LLM_API_KEY missing"
            router = ModelRouter(s)
            synth = AppSynthesizer(router=router)
            mold = build_larkspur_mold()
            files = asyncio.run(synth.synthesize_repo_files(mold))
            assert "src/app.py" in files or any(k.startswith("src/") for k in files), f"unexpected files: {list(files)}"
            mock = LarkspurMockWorld()
            url = mock.start()
            try:
                with tempfile.TemporaryDirectory() as td:
                    rd = Path(td)
                    for rel, content in files.items():
                        fp = rd / rel
                        fp.parent.mkdir(parents=True, exist_ok=True)
                        fp.write_text(content, encoding="utf-8")
                    (rd / "src/mold.json").write_text(json.dumps(mold.to_dict(), indent=2), encoding="utf-8")
                    manifest = ProductManifest.load(rd)
                    wc = WorldClient(url, app_token="a-live-synth")

                    async def smoke() -> str:
                        runner = PolyglotProcessRunner(repo_dir=rd, manifest=manifest, world=wc, delivery_timeout=25.0)
                        try:
                            ok = await runner.health_check()
                            assert ok, "health_check returned False"
                            st1, sum1 = await runner.handle_delivery(
                                "ticket.created",
                                "2026-03-08T12:00:00Z",
                                {"event_id": "ls-1", "ticket_id": "TK-1", "customer_id": "office-42", "order_id": "ORD-1", "amount": 90.0, "message": "Please refund EUR 90 for damaged box"},
                            )
                            st2, sum2 = await runner.handle_delivery(
                                "ticket.created",
                                "2026-03-08T12:00:00Z",
                                {"event_id": "ls-2", "ticket_id": "TK-2", "subscription_id": "SUB-1", "customer_id": "cust-7", "message": "Please skip Tuesday delivery"},
                            )
                            return f"model={s.model_builder} lang={manifest.language} files={len(files)} health=OK office={st1.value}({len(mock.approvals)} app) skip={st2.value}"
                        finally:
                            await runner.stop()

                    return asyncio.run(smoke())
            finally:
                mock.stop()

        rec("LIVE-SYNTH :: real MODEL_BUILDER on 23-service Larkspur mold", chk_live_synth)

    if args.live_full:
        def chk_live_full() -> str:
            from delivery_harness.config import HarnessSettings
            from delivery_harness.models import (
                DeliverRequest, DeliveryStatus, OrderKind, OrderState, SubmitOrderRequest, WorldCredentials,
            )
            from delivery_harness.orchestrator import DeliveryOrchestrator

            mock = LarkspurMockWorld()
            url = mock.start()
            try:
                with tempfile.TemporaryDirectory() as td:
                    tp = Path(td)
                    base = HarnessSettings.from_env()
                    assert base.default_llm_api_key, "DEFAULT_LLM_API_KEY missing"
                    settings = HarnessSettings(
                        harness_data_dir=tp / "data",
                        harness_repos_dir=tp / "data/repos",
                        harness_holdout_dir=tp / "data/holdout",
                        harness_ledger_db=tp / "data/ledger.db",
                        default_llm_base_url=base.default_llm_base_url,
                        default_llm_api_key=base.default_llm_api_key,
                        model_discovery=base.model_discovery,
                        model_planner=base.model_planner,
                        model_builder=base.model_builder,
                        model_examiner=base.model_examiner,
                        model_runtime_extractor=base.model_runtime_extractor,
                        examiner_llm_base_url=base.examiner_llm_base_url,
                        examiner_llm_api_key=base.examiner_llm_api_key,
                        harness_max_repair_attempts=base.harness_max_repair_attempts,
                        debug=False,
                        dev_harness_reuse_cached_mold=False,
                        dev_implement_stage=False,
                    )
                    orch = DeliveryOrchestrator(settings)

                    async def run_pipe() -> str:
                        o1 = SubmitOrderRequest(
                            order_id=f"lp-repro-{uuid.uuid4().hex[:6]}",
                            run_id=f"lp-run-{uuid.uuid4().hex[:6]}",
                            kind=OrderKind.NEW_PRODUCT,
                            client_name="Larkspur Pantry",
                            request_text="Build subscription/helpdesk ops respecting Irish packing cutoffs, office- escalations, and refund approval thresholds.",
                            virtual_now="2026-03-08T18:00:00Z",
                            world=WorldCredentials(mcp_url=url, factory_token="fac-lp", app_token="app-lp"),
                        )
                        sub = await orch.submit_order(o1)
                        st = await orch.wait_for_order(o1.order_id, timeout=args.timeout)
                        assert st.state == OrderState.LIVE, f"{st.state.value}/{st.stage}: {st.note}"
                        d1 = await orch.deliver(DeliverRequest(
                            product_id=sub.product_id,
                            request_id="lp-deliv-1",
                            kind="ticket.created",
                            virtual_now="2026-03-08T12:00:00Z",
                            payload={"event_id": "e1", "ticket_id": "TK-1", "customer_id": "office-9", "order_id": "O-1", "amount": 90.0},
                        ))
                        assert d1.status in (DeliveryStatus.HANDLED, DeliveryStatus.DEFERRED), d1
                        msg = f"v1 LIVE ({st.release.notes if st.release else ''}), office-9={d1.status.value}"
                        if args.with_change:
                            with mock.lock:
                                mock.change_mode = True
                            o2 = SubmitOrderRequest(
                                order_id=f"lp-chg-{uuid.uuid4().hex[:6]}",
                                run_id=o1.run_id,
                                kind=OrderKind.CHANGE,
                                product_id=sub.product_id,
                                client_name="Larkspur Pantry",
                                request_text="Lower refund/credit approval threshold from EUR 75 to EUR 50.",
                                virtual_now="2026-03-09T10:00:00Z",
                                world=WorldCredentials(mcp_url=url, factory_token="fac-lp", app_token="app-lp"),
                            )
                            await orch.submit_order(o2)
                            st2 = await orch.wait_for_order(o2.order_id, timeout=args.timeout)
                            assert st2.state == OrderState.LIVE, f"v2 {st2.state.value}/{st2.stage}: {st2.note}"
                            msg += " | v2 LIVE"
                        await orch.runtime.shutdown_all()
                        return msg

                    return asyncio.run(run_pipe())
            finally:
                mock.stop()

        rec("LIVE-FULL :: 23-service Larkspur mock E2E", chk_live_full)

    print("\n" + "=" * 72)
    print(f"SUMMARY: {passed} PASS | {failed} FAIL")
    print("=" * 72)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
