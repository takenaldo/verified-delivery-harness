#!/usr/bin/env python3
"""Comprehensive SimHours pipeline preflight test suite (zero external dependencies).

Tests the Verified Delivery Harness against realistic SimHours quirks BEFORE you
spend a live SimHours run window. Runs inside isolated temporary directories so
./data/ledger.db, ./data/product_repos, and ./data/holdout_store are never touched.

Modes:
  # Fast offline preflight (default, 0 LLM tokens, ~5-8s):
  PYTHONPATH=src python3 test_simhours_preflight.py

  # Check .env + ping every configured MODEL_* endpoint on OpenRouter/LLM host:
  PYTHONPATH=src python3 test_simhours_preflight.py --check-llm

  # Safely test SIMHOURS_RELAY_URL handshake (initialize + tools/list ONLY;
  # NEVER polls inbox, acks, or replies):
  PYTHONPATH=src python3 test_simhours_preflight.py --check-relay

  # Full end-to-end pipeline using your REAL configured LLM models against a
  # local SimHours-shaped HTTP mock world (isolated temp storage):
  PYTHONPATH=src python3 test_simhours_preflight.py --live-llm
  PYTHONPATH=src python3 test_simhours_preflight.py --live-llm --with-change

  # Run everything:
  PYTHONPATH=src python3 test_simhours_preflight.py --all --with-change

  # Also probe an already-running local harness HTTP server (optional):
  PYTHONPATH=src python3 test_simhours_preflight.py --server-url http://127.0.0.1:8080
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import copy
import http.server
import inspect
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# Output / reporting helpers
# ---------------------------------------------------------------------------

@dataclass
class CheckResult:
    group: str
    name: str
    status: str  # PASS | FAIL | WARN | SKIP
    ms: float
    detail: str


class PreflightReporter:
    def __init__(self, verbose: bool = False) -> None:
        self.results: List[CheckResult] = []
        self.verbose = verbose

    def add(self, group: str, name: str, status: str, ms: float, detail: str = "") -> None:
        self.results.append(CheckResult(group, name, status, ms, detail))
        tag = {"PASS": "[PASS]", "FAIL": "[FAIL]", "WARN": "[WARN]", "SKIP": "[SKIP]"}[status]
        line = f"  {tag} {group} :: {name} ({ms:.0f}ms)"
        if detail:
            line += f" — {detail}"
        print(line, flush=True)

    def run_sync(self, group: str, name: str, fn: Callable[[], Tuple[str, str] | str | None]) -> None:
        t0 = time.perf_counter()
        try:
            res = fn()
            ms = (time.perf_counter() - t0) * 1000.0
            if isinstance(res, tuple):
                status, detail = res
            else:
                status, detail = "PASS", str(res or "")
            self.add(group, name, status, ms, detail)
        except AssertionError as exc:
            ms = (time.perf_counter() - t0) * 1000.0
            self.add(group, name, "FAIL", ms, str(exc))
        except Exception as exc:
            ms = (time.perf_counter() - t0) * 1000.0
            self.add(group, name, "FAIL", ms, f"{type(exc).__name__}: {exc}")

    def summary(self) -> int:
        counts = {"PASS": 0, "FAIL": 0, "WARN": 0, "SKIP": 0}
        for r in self.results:
            counts[r.status] = counts.get(r.status, 0) + 1
        print("\n" + "=" * 78)
        print(
            f"SUMMARY: {counts['PASS']} PASS | {counts['FAIL']} FAIL | "
            f"{counts['WARN']} WARN | {counts['SKIP']} SKIP"
        )
        print("=" * 78)
        if counts["FAIL"]:
            print("Failed checks:")
            for r in self.results:
                if r.status == "FAIL":
                    print(f"  - {r.group} :: {r.name}: {r.detail}")
            return 1
        return 0


def _mask(val: str) -> str:
    return f"SET(len={len(val)})" if val else "MISSING"


def _parse_dotenv_raw(env_path: Path) -> Tuple[Dict[str, str], List[str]]:
    """Parses .env strictly the way config.py/relay_bridge.py do and reports formatting traps."""
    parsed: Dict[str, str] = {}
    issues: List[str] = []
    if not env_path.exists():
        return parsed, [f"{env_path} does not exist"]
    for idx, raw_line in enumerate(env_path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
        s = raw_line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            issues.append(f"L{idx}: leading 'export ' breaks built-in .env parser")
        if "=" not in s:
            issues.append(f"L{idx}: missing '='")
            continue
        k, v = s.split("=", 1)
        key = k.strip()
        val_raw = v.strip()
        if not (val_raw.startswith('"') or val_raw.startswith("'")) and re.search(r"\s+#", val_raw):
            issues.append(f"L{idx} ({key}): unquoted inline '# comment' will be kept in value")
        parsed[key] = val_raw.strip('"').strip("'")
    return parsed, issues


def _load_dotenv_into_env(env_path: Path = REPO_ROOT / ".env", override: bool = True) -> None:
    """Load variables from a local .env file.

    Strips a leading ``export `` and, by default, overrides stale shell
    variables so a locally present .env always wins.
    """
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        s = raw_line.strip()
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


# ---------------------------------------------------------------------------
# SimHours-shaped local HTTP Mock World Server (nested data.*, 503, phase_closed)
# ---------------------------------------------------------------------------

SIMHOURS_MOCK_TOOL_SCHEMAS = [
    {
        "name": "helpdesk_reply",
        "description": "Send a reply message on a helpdesk ticket.",
        "annotations": {"readOnlyHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "string"},
                "message": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["ticket_id", "message"],
        },
    },
    {
        "name": "helpdesk_note",
        "description": "Add an internal note to a helpdesk ticket.",
        "annotations": {"readOnlyHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "string"},
                "note": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["ticket_id", "note"],
        },
    },
    {
        "name": "helpdesk_set_status",
        "description": "Update the status of a helpdesk ticket.",
        "annotations": {"readOnlyHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "string"},
                "status": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["ticket_id", "status"],
        },
    },
    {
        "name": "assets_assign_loan",
        "description": "Assign a hardware asset loan to a user after any required approval.",
        "annotations": {"readOnlyHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "asset_id": {"type": "string"},
                "user_id": {"type": "string"},
                "due_date": {"type": "string", "description": "ISO-8601 UTC date (YYYY-MM-DD) or timestamp"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["asset_id", "user_id", "due_date"],
        },
    },
    {
        "name": "loans_list_active",
        "description": (
            'List active equipment loans. Returns {"loans": [{"id", "asset_id", '
            '"user_id", "start_date" (ISO-8601 UTC), "loan_duration_days" (int), "status"}]}.'
        ),
        "annotations": {"readOnlyHint": True},
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "policy_list",
        "description": "Read static policy reference document (phase_closed under factory discovery token).",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "teamchat_request_approval",
        "description": 'Post an approval request to a teamchat channel. Returns {"approval_id": str}.',
        "annotations": {"readOnlyHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string"},
                "summary": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["channel", "summary"],
        },
    },
    {
        "name": "teamchat_post",
        "description": "Post a notification message to a teamchat channel.",
        "annotations": {"readOnlyHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string"},
                "message": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["channel", "message"],
        },
    },
]


class SimHoursMockWorld:
    """Thread-safe HTTP MCP server mimicking real SimHours envelopes & transient faults."""

    def __init__(self, *, inject_503_once: bool = True, inject_phase_closed: bool = True) -> None:
        self.lock = threading.Lock()
        self.inject_503_once = inject_503_once
        self.inject_phase_closed = inject_phase_closed
        self._did_503 = False
        self._approval_seq = 0
        self.session_id = f"sim-sess-{uuid.uuid4().hex[:8]}"
        self.seen_session_headers: List[Optional[str]] = []
        self.calls: List[Tuple[str, str]] = []
        self.build_complete_calls: List[Dict[str, Any]] = []
        self.change_live_calls: List[Dict[str, Any]] = []
        self.practice_resets = 0
        self.change_mode = False
        self.state: Dict[str, Any] = {
            "loans": [],
            "approvals": [],
            "replies": [],
            "notes": [],
            "posts": [],
            "ticket_statuses": {},
            "idempotency_seen": {},
        }
        self._httpd: Optional[http.server.ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.url = ""

    def handle_tool(self, token: str, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        with self.lock:
            self.calls.append((token, name))
            if name == "view":
                return {
                    "ok": True,
                    "data": {
                        "run": {
                            "now_ms": 0,
                            "clock": "10:00",
                            "clock_origin": "2026-12-19T10:00:00Z",
                        },
                        "personas": [
                            {"id": "ops_lead", "role": "IT Operations Director"},
                            {"id": "finance_lead", "role": "Finance Approver"},
                        ],
                        "event_kinds": [
                            "ticket.created",
                            "approval.decided",
                            "schedule.overdue_check",
                        ],
                        "services": [t["name"] for t in SIMHOURS_MOCK_TOOL_SCHEMAS],
                    },
                    "error": None,
                    "grade": None,
                }
            if name == "ask_person":
                pid = str(args.get("persona_id") or "")
                if self.change_mode:
                    replies = {
                        "ops_lead": (
                            "Loan window is now 7 days (changed from 14 days). "
                            "Run schedule.overdue_check daily using virtual_now to flag overdue loans in #it-ops."
                        ),
                        "finance_lead": (
                            "Hardware requests strictly above $200 now require approval in #it-ops before calling "
                            "assets_assign_loan ($200 exact does not). Pass idempotency_key on every mutating call."
                        ),
                    }
                else:
                    replies = {
                        "ops_lead": (
                            "Standard equipment loan duration is 14 days. "
                            "Run schedule.overdue_check daily using virtual_now to post overdue items to #it-ops."
                        ),
                        "finance_lead": (
                            "Hardware requests strictly above $300 require approval via teamchat_request_approval in #it-ops "
                            "before calling assets_assign_loan ($300 exact does not). Return deferred while awaiting approval, "
                            "reject missing required inputs with zero mutating calls, and pass unique idempotency_key on every mutating call."
                        ),
                    }
                return {
                    "ok": True,
                    "data": {"persona_id": pid, "reply": replies.get(pid, "Follow policy strictly.")},
                    "error": None,
                    "grade": None,
                }
            if name == "policy_list" and self.inject_phase_closed:
                return {
                    "ok": False,
                    "data": None,
                    "error": {
                        "code": "phase_closed",
                        "message": "policy_list: this token is not open in this phase",
                    },
                    "grade": None,
                }
            if name == "practice_reset":
                self.practice_resets += 1
                for k in ("loans", "approvals", "replies", "notes", "posts"):
                    self.state[k].clear()
                self.state["ticket_statuses"].clear()
                self.state["idempotency_seen"].clear()
                return {"ok": True, "data": {"instance": "practice"}, "error": None, "grade": None}
            if name == "mark_build_complete":
                self.build_complete_calls.append(dict(args))
                return {"ok": True, "data": dict(args), "error": None, "grade": None}
            if name == "report_change_live":
                self.change_live_calls.append(dict(args))
                return {"ok": True, "data": dict(args), "error": None, "grade": None}

            idem = args.get("idempotency_key")
            if idem and idem in self.state["idempotency_seen"]:
                return copy.deepcopy(self.state["idempotency_seen"][idem])

            res: Dict[str, Any] = {"ok": True}
            if name == "assets_assign_loan":
                self.state["loans"].append(dict(args))
            elif name == "loans_list_active":
                res = {"loans": copy.deepcopy(self.state["loans"])}
            elif name == "teamchat_request_approval":
                self._approval_seq += 1
                app_id = f"APP-{self._approval_seq}"
                self.state["approvals"].append({"approval_id": app_id, **args})
                res = {"approval_id": app_id}
            elif name == "teamchat_post":
                self.state["posts"].append(dict(args))
            elif name == "helpdesk_reply":
                self.state["replies"].append(dict(args))
            elif name == "helpdesk_note":
                self.state["notes"].append(dict(args))
            elif name == "helpdesk_set_status":
                tid = str(args.get("ticket_id") or "")
                if not tid or args.get("status") is None:
                    return {"ok": False, "error": "missing ticket_id or status"}
                self.state["ticket_statuses"][tid] = args["status"]
            else:
                res = {"ok": True, "tool": name}

            if idem:
                self.state["idempotency_seen"][idem] = copy.deepcopy(res)
            return res

    def start(self) -> str:
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                rpc = json.loads(raw.decode("utf-8"))
                method = rpc.get("method", "")
                rpc_id = rpc.get("id")
                auth = self.headers.get("Authorization", "")
                token = auth[7:].strip() if auth.startswith("Bearer ") else ""
                sid = self.headers.get("Mcp-Session-Id")

                with owner.lock:
                    owner.seen_session_headers.append(sid)
                    if (
                        owner.inject_503_once
                        and not owner._did_503
                        and method == "tools/call"
                        and (rpc.get("params") or {}).get("name") == "view"
                    ):
                        owner._did_503 = True
                        body = json.dumps(
                            {"error": {"code": "service_unavailable", "message": "server is busy; retry shortly"}}
                        ).encode("utf-8")
                        self.send_response(503)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return

                if "id" not in rpc or method.startswith("notifications/"):
                    self.send_response(202)
                    self.send_header("Mcp-Session-Id", owner.session_id)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                if method == "initialize":
                    resp = {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "simhours-mock-world", "version": "1.0.0"},
                        },
                    }
                elif method == "tools/list":
                    resp = {"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": SIMHOURS_MOCK_TOOL_SCHEMAS}}
                elif method == "tools/call":
                    params = rpc.get("params") or {}
                    tname = params.get("name", "")
                    targs = params.get("arguments") or {}
                    out = owner.handle_tool(token, tname, targs)
                    is_err = isinstance(out, dict) and out.get("ok") is False and isinstance(out.get("error"), dict)
                    resp = {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(out)}],
                            "structuredContent": out,
                            "isError": is_err,
                        },
                    }
                else:
                    resp = {"jsonrpc": "2.0", "id": rpc_id, "result": {"ok": True}}

                body = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", owner.session_id)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._httpd.server_address[1]
        self.url = f"http://127.0.0.1:{port}/mcp"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self.url

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()


# ---------------------------------------------------------------------------
# Offline reference product runtime (stdio_jsonrpc_v1) + scripted router
# ---------------------------------------------------------------------------

_OFFLINE_PRODUCT_APP_LINES = [
    "#!/usr/bin/env python3",
    "import datetime, hashlib, json, os, re, sys",
    "from pathlib import Path",
    "",
    "HERE = Path(__file__).resolve().parent",
    'MOLD = json.loads((HERE / "mold.json").read_text(encoding="utf-8"))',
    'STATE_PATH = os.environ.get("RUNTIME_STATE_PATH", "").strip()',
    'STATE = {"processed_events": [], "pending_approvals": {}, "completed_actions": {}, "counter": 0}',
    "",
    "def load_state():",
    "    global STATE",
    "    if STATE_PATH and os.path.exists(STATE_PATH):",
    "        try:",
    '            STATE = json.loads(Path(STATE_PATH).read_text(encoding="utf-8"))',
    "        except Exception as exc:",
    '            print(f"[app] state load error: {exc}", file=sys.stderr, flush=True)',
    "",
    "def save_state():",
    "    if not STATE_PATH:",
    "        return",
    '    tmp = STATE_PATH + ".tmp"',
    '    Path(tmp).write_text(json.dumps(STATE), encoding="utf-8")',
    "    os.replace(tmp, STATE_PATH)",
    "",
    "def emit(obj):",
    '    sys.stdout.write(json.dumps(obj) + "\\n")',
    "    sys.stdout.flush()",
    "",
    "def idem(tool_name, *parts):",
    '    raw = "|".join([tool_name, *[str(p) for p in parts]])',
    '    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]',
    "",
    "def world_call(tool_name, arguments, idem_key=None):",
    '    STATE["counter"] += 1',
    '    cid = f"wc-{STATE[\'counter\']}"',
    '    emit({"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": idem_key}})',
    "    line = sys.stdin.readline()",
    "    if not line:",
    '        return None, "EOF waiting for world.call reply"',
    "    resp = json.loads(line)",
    '    if "error" in resp:',
    '        return None, str(resp["error"])',
    '    return resp.get("result"), None',
    "",
    "def parse_date(val):",
    '    m = re.match(r"^(\\d{4}-\\d{2}-\\d{2})", str(val or "").strip())',
    "    return datetime.date.fromisoformat(m.group(1)) if m else None",
    "",
    "def extract_amount(payload):",
    '    for key in ("amount_usd", "amount", "loan_amount_usd"):',
    '        if key in payload and payload[key] not in (None, ""):',
    "            try:",
    "                return float(payload[key])",
    "            except Exception:",
    "                return None",
    '    text = f"{payload.get(\'subject\', \'\')} {payload.get(\'message\', \'\')} {payload.get(\'description\', \'\')}"',
    '    m = re.search(r"\\$\\s*([0-9][0-9,]*(?:\\.[0-9]{1,2})?)", text)',
    '    return float(m.group(1).replace(",", "")) if m else None',
    "",
    "def handle_deliver(params):",
    "    load_state()",
    '    kind = str(params.get("kind") or "")',
    '    vnow = str(params.get("virtual_now") or "")',
    '    payload = params.get("payload") or {}',
    '    version = str(MOLD.get("version") or "v1")',
    '    pp = MOLD.get("policy_params") or {}',
    '    threshold = float(pp.get("approval_threshold_usd", 300))',
    '    loan_days = int(pp.get("loan_duration_days", 14))',
    '    channel = str(pp.get("approval_channel", "#it-ops"))',
    '    event_id = str(payload.get("event_id") or "") or hashlib.sha256(json.dumps({"kind": kind, "payload": payload}, sort_keys=True).encode()).hexdigest()[:16]',
    '    if event_id in STATE["processed_events"]:',
    '        return "handled", f"Duplicate event {event_id} ignored (R3) under {version}"',
    "    today = parse_date(vnow) or datetime.date(2026, 12, 19)",
    '    if kind == "ticket.created":',
    '        ticket_id = str(payload.get("ticket_id") or "")',
    '        asset_id = str(payload.get("asset_id") or "")',
    '        user_id = str(payload.get("user_id") or "")',
    "        amount = extract_amount(payload)",
    "        if not ticket_id or not asset_id or not user_id or amount is None:",
    '            return "rejected", f"Missing required fields for {ticket_id or \'unknown\'} (R1) under {version}"',
    "        due_date = (today + datetime.timedelta(days=loan_days)).isoformat()",
    "        if amount > threshold:",
    '            res, err = world_call("teamchat_request_approval", {"channel": channel, "summary": f"Ticket {ticket_id} {asset_id} (${amount:.2f})"}, idem("teamchat_request_approval", ticket_id, event_id))',
    '            if err or not isinstance(res, dict) or not res.get("approval_id"):',
    '                return "rejected", f"Approval failed for {ticket_id} (R2) under {version}: {err}"',
    '            aid = str(res["approval_id"])',
    '            STATE["pending_approvals"][aid] = {"ticket_id": ticket_id, "asset_id": asset_id, "user_id": user_id, "due_date": due_date, "amount": amount}',
    '            STATE["processed_events"].append(event_id)',
    "            save_state()",
    '            return "deferred", f"Approval requested ({aid}) for {ticket_id} (>${threshold:.0f}, {loan_days} days) (R2) under {version}"',
    '        _, err = world_call("assets_assign_loan", {"asset_id": asset_id, "user_id": user_id, "due_date": due_date}, idem("assets_assign_loan", ticket_id, asset_id, user_id))',
    "        if err:",
    '            return "rejected", f"Loan assignment failed: {err} (R1) under {version}"',
    '        world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Assigned {asset_id} due {due_date} under {version}"}, idem("helpdesk_reply", ticket_id, event_id))',
    '        STATE["processed_events"].append(event_id)',
    "        save_state()",
    '        return "handled", f"Assigned {asset_id} to {user_id} for {loan_days} days (due {due_date}, thr=${threshold:.0f}) (R1) under {version}"',
    '    if kind == "approval.decided":',
    '        aid = str(payload.get("approval_id") or "")',
    '        is_approved = (payload.get("approved") is True) or (str(payload.get("decision") or "").strip().lower() == "approved")',
    '        pending = STATE["pending_approvals"].get(aid)',
    '        if not pending or aid in STATE["completed_actions"]:',
    '            STATE["processed_events"].append(event_id)',
    "            save_state()",
    '            return "handled", f"No pending action or already finalized for {aid} (R2) under {version}"',
    "        if is_approved:",
    '            _, err = world_call("assets_assign_loan", {"asset_id": pending["asset_id"], "user_id": pending["user_id"], "due_date": pending["due_date"]}, idem("assets_assign_loan", pending["ticket_id"], aid))',
    "            if err:",
    '                return "rejected", f"Failed executing approved loan {aid}: {err} (R2) under {version}"',
    '            STATE["completed_actions"][aid] = "approved"',
    '            STATE["processed_events"].append(event_id)',
    "            save_state()",
    '            return "handled", f"Approved and assigned {pending[\'asset_id\']} via {aid} (R2) under {version}"',
    '        STATE["completed_actions"][aid] = "rejected"',
    '        STATE["processed_events"].append(event_id)',
    "        save_state()",
    '        return "handled", f"Declined approval {aid} cleanly (R2) under {version}"',
    '    if kind == "schedule.overdue_check":',
    '        res, err = world_call("loans_list_active", {}, None)',
    "        if err:",
    '            return "rejected", f"Failed listing loans: {err} (R3) under {version}"',
    "        loans = []",
    "        if isinstance(res, dict):",
    '            for key in ("loans", "records", "items"):',
    "                val = res.get(key)",
    "                if isinstance(val, list) and val:",
    "                    loans = val",
    "                    break",
    "                if isinstance(val, dict) and val:",
    "                    loans = list(val.values())",
    "                    break",
    "        overdue = []",
    "        for ln in loans:",
    "            if not isinstance(ln, dict):",
    "                continue",
    '            sd = parse_date(ln.get("start_date") or ln.get("due_date"))',
    '            dur = int(ln.get("loan_duration_days") or loan_days)',
    "            if sd and (today - sd).days > dur:",
    '                overdue.append(ln.get("asset_id") or ln.get("id") or "loan")',
    "        if overdue:",
    '            world_call("teamchat_post", {"channel": channel, "message": f"Overdue ({len(overdue)}): {\', \'.join(str(x) for x in overdue)}"}, idem("teamchat_post", "overdue", today.isoformat()))',
    '        STATE["processed_events"].append(event_id)',
    "        save_state()",
    '        return "handled", f"Overdue check complete: {len(overdue)} overdue (R3) under {version}"',
    '    return "rejected", f"Unrecognized event kind \'{kind}\' under {version}"',
    "",
    "def main():",
    "    load_state()",
    "    for raw in sys.stdin:",
    "        raw = raw.strip()",
    "        if not raw:",
    "            continue",
    "        msg = None",
    "        try:",
    "            msg = json.loads(raw)",
    '            rid, method, params = msg.get("id"), msg.get("method"), (msg.get("params") or {})',
    '            if method == "health":',
    '                emit({"id": rid, "result": {"ok": True, "version": MOLD.get("version", "v1")}})',
    '            elif method == "deliver":',
    "                status, summary = handle_deliver(params)",
    '                emit({"id": rid, "result": {"status": status, "summary": summary}})',
    "            else:",
    '                emit({"id": rid, "error": f"Unknown method: {method}"})',
    "        except Exception as exc:",
    '            rid = msg.get("id") if isinstance(msg, dict) else None',
    '            emit({"id": rid, "result": {"status": "rejected", "summary": f"Runtime error: {exc}"}})',
    "",
    'if __name__ == "__main__":',
    "    main()",
    "",
]
_OFFLINE_PRODUCT_APP_PY = "\n".join(_OFFLINE_PRODUCT_APP_LINES)


class ScriptedOfflineRouter:
    """Deterministic ModelRouter drop-in testing full pipeline logic with 0 LLM tokens."""

    def __init__(self) -> None:
        self.calls: List[str] = []

    def resolve_stage(self, stage: str, gateway: Any = None) -> Any:
        from delivery_harness.routing.router import ModelEndpoint
        return ModelEndpoint(
            stage=stage,
            harness_name=f"scripted-{stage}",
            model_name="scripted-offline-model",
            base_url="http://offline.local",
            api_key="scripted-key",
        )

    async def complete(
        self,
        stage: str,
        system_prompt: str,
        user_prompt: str,
        *,
        gateway: Any = None,
        temperature: float = 0.0,
        max_tokens: Optional[int] = 4096,
        response_format: Optional[Dict[str, Any]] = None,
        fallback_fn: Optional[Any] = None,
    ) -> Any:
        from delivery_harness.routing.router import CompletionResult
        self.calls.append(stage)
        kwargs: Dict[str, Any] = dict(
            model="scripted-offline-model",
            harness=f"scripted-{stage}",
            prompt_tokens=10,
            completion_tokens=10,
            cost_usd=0.0,
            latency_ms=1.0,
        )
        if "finish_reason" in inspect.signature(CompletionResult).parameters:
            kwargs["finish_reason"] = "stop"

        if stage == "discover":
            if "doc_tools" in system_prompt:
                return CompletionResult(text='{"doc_tools":["policy_list"]}', **kwargs)
            return CompletionResult(
                text="What are the exact thresholds, durations, channels, and approval rules?",
                **kwargs,
            )

        if stage == "plan":
            if "Available host runtimes:" in user_prompt:
                return CompletionResult(
                    text='{"language":"python","test_language":"python","rationale":"Stdlib Python ideal for JSON-RPC"}',
                    **kwargs,
                )
            is_change = "Order kind: change" in user_prompt
            threshold = 200 if is_change else 300
            days = 7 if is_change else 14
            mold_json = {
                "summary": f"Equipment loan routing with ${threshold} approval threshold and {days}-day window.",
                "target_language": "python",
                "language_rationale": "Stdlib Python fits stdio_jsonrpc_v1.",
                "test_language": "python",
                "success_metrics": {},
                "event_kinds": ["ticket.created", "approval.decided", "schedule.overdue_check"],
                "policy_params": {
                    "approval_threshold_usd": threshold,
                    "loan_duration_days": days,
                    "approval_channel": "#it-ops",
                },
                "rules": [
                    {
                        "rule_id": "R1",
                        "title": "Routine loan assignment",
                        "description": f"Assign loan directly via assets_assign_loan (due_date = virtual_now + {days} days) when amount <= {threshold}. Reject missing fields.",
                        "deterministic": True,
                    },
                    {
                        "rule_id": "R2",
                        "title": "High-value approval gate",
                        "description": f"When amount > {threshold}, call teamchat_request_approval in #it-ops and return deferred. On approval.decided, assign once if approved else close cleanly.",
                        "deterministic": True,
                    },
                    {
                        "rule_id": "R3",
                        "title": "Daily overdue check",
                        "description": f"On schedule.overdue_check, list active loans and post overdue items (> {days} days) to #it-ops.",
                        "deterministic": True,
                    },
                ],
                "decisions": [],
            }
            return CompletionResult(text=json.dumps(mold_json), **kwargs)

        if stage == "implement":
            bundle = {
                "manifest": {
                    "product_id": "placeholder",
                    "version": "v1",
                    "language": "python",
                    "rationale": "Stdlib Python",
                    "build_command": ["python3", "-m", "py_compile", "src/app.py"],
                    "run_command": ["python3", "src/app.py"],
                    "test_language": "python",
                    "test_command": None,
                    "protocol": "stdio_jsonrpc_v1",
                },
                "files": {
                    "src/app.py": _OFFLINE_PRODUCT_APP_PY,
                    "src/__init__.py": "",
                    "pyproject.toml": '[project]\nname = "loan-app"\nversion = "0.1.0"\ndependencies = []\n',
                    "README.md": "# Loan App\n",
                    ".gitignore": ".env\n__pycache__/\n",
                    ".gitattributes": "* text=auto eol=lf\n",
                    ".editorconfig": "root = true\n",
                    ".env.example": "RUNTIME_STATE_PATH=\n",
                    "CHANGELOG.md": "# Changelog\n",
                    "Makefile": ".PHONY: check run\ncheck:\n\tpython3 -m py_compile src/app.py\nrun:\n\tpython3 src/app.py\n",
                },
            }
            return CompletionResult(text=json.dumps(bundle), **kwargs)

        if stage == "verify_holdout":
            m_thr = re.search(r'"approval_threshold_usd":\s*(\d+)', user_prompt)
            m_days = re.search(r'"loan_duration_days":\s*(\d+)', user_prompt)
            thr = int(m_thr.group(1)) if m_thr else 300
            days = int(m_days.group(1)) if m_days else 14
            cases = [
                {
                    "case_id": "TC-01-routine-exact-boundary",
                    "description": f"Exact boundary ${thr} assigns loan directly",
                    "rules": ["R1"],
                    "virtual_now": "2026-12-19T10:00:00Z",
                    "seed_state": {},
                    "events": [{
                        "kind": "ticket.created",
                        "payload": {
                            "event_id": "evt-01",
                            "ticket_id": "T-01",
                            "asset_id": "A-01",
                            "user_id": "U-01",
                            "amount_usd": thr,
                        },
                    }],
                    "expected_status": "handled",
                    "expected_summary_contains": [],
                    "state_assertions": [
                        {"collection": "actions", "op": "len_eq", "value": 1},
                        {"collection": "actions", "op": "any_field_eq", "field": "tool", "value": "assets_assign_loan"},
                        {"collection": "replies", "op": "len_eq", "value": 1},
                    ],
                },
                {
                    "case_id": "TC-02-high-value-deferred",
                    "description": f"Amount above ${thr} requests approval and defers",
                    "rules": ["R2"],
                    "virtual_now": "2026-12-19T10:00:00Z",
                    "seed_state": {},
                    "events": [{
                        "kind": "ticket.created",
                        "payload": {
                            "event_id": "evt-02",
                            "ticket_id": "T-02",
                            "asset_id": "A-02",
                            "user_id": "U-02",
                            "amount_usd": thr + 1,
                        },
                    }],
                    "expected_status": "deferred",
                    "expected_summary_contains": [],
                    "state_assertions": [
                        {"collection": "approvals", "op": "len_eq", "value": 1},
                        {"collection": "approvals", "op": "any_field_eq", "field": "channel", "value": "#it-ops"},
                        {"collection": "actions", "op": "len_eq", "value": 0},
                    ],
                },
                {
                    "case_id": "TC-03-approval-replay-once",
                    "description": "Approved decision replayed twice executes exactly once",
                    "rules": ["R2"],
                    "virtual_now": "2026-12-19T10:00:00Z",
                    "seed_state": {},
                    "events": [
                        {
                            "kind": "ticket.created",
                            "payload": {
                                "event_id": "evt-03a",
                                "ticket_id": "T-03",
                                "asset_id": "A-03",
                                "user_id": "U-03",
                                "amount_usd": thr + 150,
                            },
                        },
                        {
                            "kind": "approval.decided",
                            "repeat": 2,
                            "payload": {
                                "event_id": "evt-03b",
                                "approval_id": "AUTO_FIRST_APPROVAL",
                                "approved": True,
                                "decision": "approved",
                            },
                        },
                    ],
                    "expected_status": "handled",
                    "expected_summary_contains": [],
                    "state_assertions": [
                        {"collection": "actions", "op": "len_eq", "value": 1},
                        {"collection": "actions", "op": "any_field_eq", "field": "tool", "value": "assets_assign_loan"},
                    ],
                },
                {
                    "case_id": "TC-04-overdue-schedule",
                    "description": "Overdue loan flagged in #it-ops",
                    "rules": ["R3"],
                    "virtual_now": "2026-12-19T10:00:00Z",
                    "seed_state": {
                        "loans": {
                            "L-1": {
                                "id": "L-1",
                                "asset_id": "A-OLD",
                                "user_id": "U-9",
                                "start_date": "2026-11-01T00:00:00Z",
                                "loan_duration_days": days,
                                "status": "active",
                            }
                        }
                    },
                    "events": [{"kind": "schedule.overdue_check", "payload": {"event_id": "evt-04"}}],
                    "expected_status": "handled",
                    "expected_summary_contains": [],
                    "state_assertions": [
                        {"collection": "posts", "op": "len_eq", "value": 1},
                        {"collection": "posts", "op": "any_field_eq", "field": "channel", "value": "#it-ops"},
                    ],
                },
                {
                    "case_id": "TC-05-missing-input-rejected",
                    "description": "Missing amount rejected with zero side effects",
                    "rules": ["R1"],
                    "virtual_now": "2026-12-19T10:00:00Z",
                    "seed_state": {},
                    "events": [{
                        "kind": "ticket.created",
                        "payload": {"event_id": "evt-05", "ticket_id": "T-05", "asset_id": "A-05", "user_id": "U-05"},
                    }],
                    "expected_status": "rejected",
                    "expected_summary_contains": [],
                    "state_assertions": [
                        {"collection": "actions", "op": "len_eq", "value": 0},
                        {"collection": "approvals", "op": "len_eq", "value": 0},
                        {"collection": "replies", "op": "len_eq", "value": 0},
                    ],
                },
                {
                    "case_id": "TC-BAD-contradictory-approval",
                    "description": "Should be skipped by holdout.py contradictory-approval guard",
                    "rules": ["R2"],
                    "virtual_now": "2026-12-19T10:00:00Z",
                    "seed_state": {},
                    "events": [{
                        "kind": "ticket.created",
                        "payload": {
                            "event_id": "evt-bad",
                            "ticket_id": "T-BAD",
                            "asset_id": "A-BAD",
                            "user_id": "U-BAD",
                            "amount_usd": thr + 100,
                        },
                    }],
                    "expected_status": "handled",
                    "expected_summary_contains": [],
                    "state_assertions": [
                        {"collection": "approvals", "op": "len_eq", "value": 1},
                    ],
                },
            ]
            return CompletionResult(text=json.dumps(cases), **kwargs)

        raise RuntimeError(f"Unexpected scripted stage: {stage}")


# ---------------------------------------------------------------------------
# Individual test suites
# ---------------------------------------------------------------------------

def run_env_checks(rep: PreflightReporter, *, strict_llm: bool = False) -> None:
    env_path = REPO_ROOT / ".env"

    def check_dotenv_syntax() -> Tuple[str, str]:
        if not env_path.exists():
            return "WARN", f"{env_path} not found (relying on shell env vars only)"
        _, issues = _parse_dotenv_raw(env_path)
        if issues:
            return "FAIL", "; ".join(issues)
        return "PASS", ".env syntax clean (no 'export ' prefixes or inline '# comments')"

    def check_loaded_settings() -> Tuple[str, str]:
        from delivery_harness.config import HarnessSettings
        s = HarnessSettings.from_env()
        relay_key = os.environ.get("SIMHOURS_RELAY_KEY", "").strip()
        auth_ok = bool(s.harness_auth_secret and s.harness_auth_secret != "dev-secret-change-me")
        warns: List[str] = []
        fails: List[str] = []
        if not relay_key:
            warns.append("SIMHOURS_RELAY_KEY not set")
        if not auth_ok:
            warns.append("HARNESS_AUTH_SECRET / SIMHOURS_SIGNING_SECRET still default")
        if not s.default_llm_api_key:
            (fails if strict_llm else warns).append("DEFAULT_LLM_API_KEY missing")
        if "your-org" in (s.harness_repo_url or ""):
            warns.append(f"HARNESS_REPO_URL is placeholder ({s.harness_repo_url})")
        if s.debug and (s.dev_harness_reuse_cached_mold or s.dev_implement_stage):
            fails.append(
                f"DEBUG=true with cache shortcut enabled "
                f"(reuse_mold={s.dev_harness_reuse_cached_mold}, impl_cache={s.dev_implement_stage})"
            )
        models = {
            "discover": s.model_discovery,
            "plan": s.model_planner,
            "implement": s.model_builder,
            "verify_holdout": s.model_examiner,
            "runtime_extract": s.model_runtime_extractor,
        }
        degraded = [k for k, v in models.items() if v == "nvidia/nemotron-3-ultra-550b-a55b:free"]
        if degraded:
            msg = f"still using degraded model nvidia/nemotron-3-ultra-550b-a55b:free on {degraded}"
            (fails if strict_llm else warns).append(msg)
        detail = (
            f"relay_key={_mask(relay_key)}, llm_key={_mask(s.default_llm_api_key)}, "
            f"auth={_mask('' if not auth_ok else s.harness_auth_secret)}, "
            f"models={models}"
        )
        if fails:
            return "FAIL", "; ".join(fails) + f" | {detail}"
        if warns:
            return "WARN", "; ".join(warns) + f" | {detail}"
        return "PASS", detail

    def check_duplicate_relay_bridge() -> Tuple[str, str]:
        dup = REPO_ROOT / "src" / "delivery_harness" / "relay_bridge.py"
        root = REPO_ROOT / "relay_bridge.py"
        if not root.exists():
            return "FAIL", "root relay_bridge.py missing!"
        if dup.exists():
            return "WARN", "duplicate src/delivery_harness/relay_bridge.py still exists (remove to avoid drift)"
        return "PASS", "single canonical relay_bridge.py at repo root"

    def check_part2_patch_status() -> Tuple[str, str]:
        from delivery_harness.builder.synthesizer import AppSynthesizer
        from delivery_harness.examiner import holdout
        from delivery_harness.routing.router import CompletionResult
        present = []
        missing = []
        for label, ok in [
            ("router.finish_reason", "finish_reason" in inspect.signature(CompletionResult).parameters),
            ("holdout._values_equal_for_field", hasattr(holdout, "_values_equal_for_field")),
            ("synthesizer._extract_failing_file", hasattr(AppSynthesizer, "_extract_failing_file")),
        ]:
            (present if ok else missing).append(label)
        if missing:
            return "WARN", f"optional Part 2 patch not applied ({missing}); tests adapt automatically"
        return "PASS", f"Part 2 patches detected ({present})"

    rep.run_sync("ENV", "dotenv formatting", check_dotenv_syntax)
    rep.run_sync("ENV", "settings & dev-cache safety", check_loaded_settings)
    rep.run_sync("ENV", "relay_bridge.py canonical copy", check_duplicate_relay_bridge)
    rep.run_sync("ENV", "optional Part 2 patch detection", check_part2_patch_status)


def run_component_tests(rep: PreflightReporter) -> None:
    def test_relay_client_resilience() -> Tuple[str, str]:
        import relay_bridge
        state: Dict[str, Any] = {"calls": 0, "sids": [], "acked": [], "replied": []}

        class MockRelay(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                return

            def do_POST(self) -> None:
                state["calls"] += 1
                state["sids"].append(self.headers.get("Mcp-Session-Id"))
                rpc = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                method = rpc.get("method", "")
                if state["calls"] == 2:
                    self.send_response(503)
                    self.send_header("Retry-After", "0.5")
                    self.end_headers()
                    self.wfile.write(b'{"error":{"code":"service_unavailable","message":"busy"}}')
                    return
                if "id" not in rpc:
                    self.send_response(202)
                    self.send_header("Mcp-Session-Id", "relay-sess-1")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if method == "initialize":
                    out = {"jsonrpc": "2.0", "id": rpc["id"], "result": {"ok": True}}
                elif method == "tools/list":
                    out = {
                        "jsonrpc": "2.0",
                        "id": rpc["id"],
                        "result": {
                            "tools": [
                                {"name": "endpoint_inbox_next", "inputSchema": {}},
                                {"name": "endpoint_inbox_ack", "inputSchema": {}},
                                {"name": "endpoint_reply", "inputSchema": {}},
                            ]
                        },
                    }
                else:
                    tname = (rpc.get("params") or {}).get("name")
                    targs = (rpc.get("params") or {}).get("arguments") or {}
                    if tname == "endpoint_inbox_ack":
                        state["acked"].append(targs.get("message_id"))
                    elif tname == "endpoint_reply":
                        state["replied"].append(targs.get("message_id"))
                    out = {"jsonrpc": "2.0", "id": rpc["id"], "result": {"structuredContent": {"ok": True}}}
                body = json.dumps(out).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", "relay-sess-1")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockRelay)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            rc = relay_bridge.KeepAliveRelayClient(f"http://127.0.0.1:{httpd.server_address[1]}/mcp", "rk-test")
            rc.connect()
            rc.call_tool("endpoint_inbox_next", {"wait_s": 1})
            rc.call_tool("endpoint_inbox_ack", {"message_id": "m-1"})
            rc.call_tool("endpoint_reply", {"message_id": "m-1", "output": {"ok": True}})
            assert "endpoint_inbox_next" in rc.tool_schemas
            assert state["acked"] == ["m-1"] and state["replied"] == ["m-1"]
            if "relay-sess-1" not in state["sids"]:
                return "WARN", "503 ok but Mcp-Session-Id not forwarded (Part 1 relay_bridge.py missing?)"
            return "PASS", f"recovered from HTTP 503, forwarded Mcp-Session-Id, calls={state['calls']}"
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_world_client_simhours_quirks() -> Tuple[str, str]:
        from delivery_harness.world.client import WorldClient
        mock = SimHoursMockWorld(inject_503_once=True, inject_phase_closed=True)
        url = mock.start()
        try:
            wc = WorldClient(url, factory_token="fac-tok", app_token="app-tok", max_retries=3, base_backoff=0.1)
            view = asyncio.run(wc.view())
            assert isinstance(view.get("data"), dict) and "personas" in view["data"], f"unexpected view={view}"
            assert mock._did_503, "expected injected 503 to fire"
            assert mock.session_id in mock.seen_session_headers, "Mcp-Session-Id not sent back to server"
            reply = asyncio.run(wc.ask_person("ops_lead", "What is the loan duration?"))
            assert isinstance(reply, str) and "14 days" in reply, f"ask_person did not unwrap data.reply: {reply!r}"
            tools = asyncio.run(wc.list_tools())
            assert len(tools) == len(SIMHOURS_MOCK_TOOL_SCHEMAS), f"expected {len(SIMHOURS_MOCK_TOOL_SCHEMAS)} tools, got {len(tools)}"
            return "PASS", f"503 retried, Mcp-Session-Id kept, data.reply unwrapped, {len(tools)} tool schemas listed"
        finally:
            mock.stop()

    def test_traffic_no_v0_cache() -> Tuple[str, str]:
        from delivery_harness.ledger.store import AuditLedger
        from delivery_harness.models import DeliverRequest, DeliveryStatus
        from delivery_harness.runtime.blue_green import BlueGreenRuntimeManager
        from delivery_harness.traffic.channel import TrafficChannel
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "ledger.db"
            tc = TrafficChannel(db_path=db, runtime=BlueGreenRuntimeManager(), ledger=AuditLedger(db))
            r = asyncio.run(tc.deliver(DeliverRequest("unbuilt-prod", "req-v0", "ticket.created", "2026-12-19T10:00:00Z", {})))
            assert r.status == DeliveryStatus.DEFERRED and r.served_by_version == "v0"
            assert tc._get_cached("req-v0") is None, "v0 deferred miss was permanently cached in SQLite!"
        return "PASS", "v0 deferred misses are NOT permanently cached"

    def test_auth_modes() -> Tuple[str, str]:
        from delivery_harness.front_door.auth import (
            build_auth_headers,
            build_standard_webhook_headers,
            verify_incoming_request,
        )
        body = b'{"jsonrpc":"2.0","id":"1","method":"tools/list"}'
        plain_wh = build_standard_webhook_headers("plain-secret", body, webhook_id="wh-plain")
        assert verify_incoming_request(secret="plain-secret", authorization_header=None, signature_header=None, raw_body=body, headers=plain_wh) == "wh-plain"
        whsec = "whsec_dGVzdHNlY3JldGtleTEyMzQ1Njc4OTA="
        whsec_h = build_standard_webhook_headers(whsec, body, webhook_id="wh-b64")
        assert verify_incoming_request(secret=whsec, authorization_header=None, signature_header=None, raw_body=body, headers=whsec_h) == "wh-b64"
        hmac_h = build_auth_headers("sec123", body, include_hmac=True)
        verify_incoming_request(secret="sec123", authorization_header=hmac_h["Authorization"], signature_header=hmac_h["X-SimHours-Signature"], raw_body=body)
        bearer_h = build_auth_headers("sec123", body, include_hmac=False)
        verify_incoming_request(secret="sec123", authorization_header=bearer_h["Authorization"], signature_header=None, raw_body=body, require_hmac=False)
        return "PASS", "Standard Webhooks (plain & whsec_), Bearer+HMAC, and Bearer-only verified"

    def test_synthesizer_escaping_retry() -> Tuple[str, str]:
        from delivery_harness.builder.synthesizer import AppSynthesizer
        from delivery_harness.models import ProductMold
        from delivery_harness.routing.router import CompletionResult

        class EscapingRouter:
            def __init__(self) -> None:
                self.n = 0
                self.prompts: List[str] = []

            def resolve_stage(self, stage: str, gateway: Any = None) -> Any:
                return type("EP", (), {"api_key": "k", "model_name": "m", "harness_name": "h"})()

            async def complete(self, stage: str, system_prompt: str, user_prompt: str, **kw: Any) -> Any:
                self.n += 1
                self.prompts.append(user_prompt)
                kwargs: Dict[str, Any] = dict(model="m", harness="h", prompt_tokens=1, completion_tokens=1, cost_usd=0.0, latency_ms=1.0)
                if "finish_reason" in inspect.signature(CompletionResult).parameters:
                    kwargs["finish_reason"] = "stop"
                if self.n == 1:
                    payload = {
                        "manifest": {"build_command": ["python3", "-m", "py_compile", "src/app.py"], "run_command": ["python3", "src/app.py"]},
                        "files": {"src/app.py": 'import re\nm = re.search(r"address[:"]?\\s*(.+)", "address: 1 Main")\n'},
                    }
                    return CompletionResult(text=json.dumps(payload), **kwargs)
                if hasattr(AppSynthesizer, "_extract_failing_file"):
                    return CompletionResult(
                        text=json.dumps({"file": "src/app.py", "content": "import re\nm = re.search(r'address[:\"]?\\s*(.+)', 'address: 1 Main')\n"}),
                        **kwargs,
                    )
                payload = {
                    "manifest": {"build_command": ["python3", "-m", "py_compile", "src/app.py"], "run_command": ["python3", "src/app.py"]},
                    "files": {"src/app.py": "import re\nm = re.search(r'address[:\"]?\\s*(.+)', 'address: 1 Main')\n"},
                }
                return CompletionResult(text=json.dumps(payload), **kwargs)

        rt = EscapingRouter()
        mold = ProductMold(product_id="p-esc", version="v1", client_name="C", summary="S", target_language="python", test_language="python", event_kinds=["ticket.created"])
        out = asyncio.run(AppSynthesizer(rt).synthesize_repo_files(mold))
        assert rt.n == 2 and "SyntaxError" in rt.prompts[1]
        compile(out["src/app.py"], "src/app.py", "exec")
        mode = "single-file patch" if hasattr(AppSynthesizer, "_extract_failing_file") else "full-bundle retry"
        return "PASS", f"caught nested quote SyntaxError and recovered via {mode}"

    def test_contract_probes() -> Tuple[str, str]:
        from delivery_harness.config import HarnessSettings
        from delivery_harness.front_door.auth import build_auth_headers
        from delivery_harness.front_door.server import FrontDoorServer
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            secret = "preflight-secret"
            srv = FrontDoorServer(settings=HarnessSettings(
                harness_data_dir=tp / "data",
                harness_repos_dir=tp / "data" / "repos",
                harness_holdout_dir=tp / "data" / "holdout",
                harness_ledger_db=tp / "data" / "ledger.db",
                harness_auth_secret=secret,
                harness_require_auth=True,
                harness_require_hmac=True,
                default_llm_api_key="probe-key",
            ))
            port = srv.start_background("127.0.0.1", 0)
            base = f"http://127.0.0.1:{port}"
            try:
                def call_mcp(tool: str, args: Dict[str, Any], timeout: float = 5.0) -> Tuple[int, Dict[str, Any], float]:
                    raw = json.dumps({"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "tools/call", "params": {"name": tool, "arguments": args}}).encode()
                    hdrs = {"Content-Type": "application/json", **build_auth_headers(secret, raw, include_hmac=True)}
                    req = urllib.request.Request(f"{base}/mcp", data=raw, method="POST", headers=hdrs)
                    t0 = time.perf_counter()
                    with urllib.request.urlopen(req, timeout=timeout) as r:
                        data = json.loads(r.read().decode("utf-8"))
                    ms = (time.perf_counter() - t0) * 1000.0
                    sc = (data.get("result") or {}).get("structuredContent") or {}
                    return r.status, sc, ms

                code, desc, ms_d = call_mcp("describe", {}, timeout=1.5)
                assert code == 200 and desc.get("contract_version") == "1" and ms_d <= 1500
                probe_order = {
                    "order_id": "check-order_id",
                    "run_id": "check-run_id",
                    "kind": "new_product",
                    "client_name": "check-client_name",
                    "request_text": "check",
                    "virtual_now": "2026-01-05T08:00:00+00:00",
                    "world": {"mcp_url": "check-mcp_url", "factory_token": "f", "app_token": "a"},
                }
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    f1 = pool.submit(call_mcp, "submit_order", probe_order)
                    f2 = pool.submit(call_mcp, "describe", {}, 1.5)
                    c1, s1, _ = f1.result()
                    c2, _, ms2 = f2.result()
                assert c1 == 200 and s1.get("accepted") is True and c2 == 200 and ms2 <= 1500
                pid = s1["product_id"]
                _, s1_dup, _ = call_mcp("submit_order", probe_order)
                assert s1_dup["product_id"] == pid
                time.sleep(0.3)
                _, st_res, _ = call_mcp("order_status", {"order_id": "check-order_id"})
                assert st_res["state"] == "failed" and st_res["stage"] == "discover"
                assert "check-mcp_url" in st_res.get("note", ""), f"unexpected note={st_res}"
                _, d_res, _ = call_mcp("deliver", {"product_id": pid, "request_id": "check-req", "kind": "check-kind", "virtual_now": "2026-01-05T08:00:00+00:00", "payload": {}})
                assert d_res["status"] == "deferred" and d_res["served_by_version"] == "v0"
                return "PASS", f"describe={ms_d:.0f}ms, concurrent={ms2:.0f}ms, check-mcp_url failed cleanly"
            finally:
                srv.stop()

    def test_offline_e2e_pipeline() -> Tuple[str, str]:
        from delivery_harness.config import HarnessSettings
        from delivery_harness.models import (
            DeliverRequest, DeliveryStatus, OrderKind, OrderState, SubmitOrderRequest, WorldCredentials,
        )
        from delivery_harness.orchestrator import DeliveryOrchestrator

        mock = SimHoursMockWorld(inject_503_once=True, inject_phase_closed=True)
        url = mock.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                tp = Path(td)
                settings = HarnessSettings(
                    harness_data_dir=tp / "data",
                    harness_repos_dir=tp / "data" / "repos",
                    harness_holdout_dir=tp / "data" / "holdout",
                    harness_ledger_db=tp / "data" / "ledger.db",
                    harness_max_repair_attempts=2,
                    debug=False,
                    default_llm_api_key="scripted",
                )
                orch = DeliveryOrchestrator(settings)
                scripted = ScriptedOfflineRouter()
                orch.router = scripted
                orch.discovery.router = scripted
                orch.synthesizer.router = scripted
                orch.examiner.router = scripted

                async def run_flow() -> Tuple[str, Dict[str, Any]]:
                    o1 = SubmitOrderRequest(
                        order_id="sim-pre-v1",
                        run_id="sim-pre-run",
                        kind=OrderKind.NEW_PRODUCT,
                        client_name="Preflight Ops",
                        request_text="Manage equipment loans; approve above $300 in #it-ops; 14-day window; daily overdue check.",
                        virtual_now="2026-12-19T10:00:00Z",
                        world=WorldCredentials(mcp_url=url, factory_token="fac-pre", app_token="app-pre"),
                    )
                    sub1 = await orch.submit_order(o1)
                    st1 = await orch.wait_for_order("sim-pre-v1", timeout=45.0)
                    assert st1.state == OrderState.LIVE, f"v1 failed: {st1}"
                    pid = sub1.product_id

                    h1 = json.loads((tp / "data" / "holdout" / pid / "holdout_v1.json").read_text(encoding="utf-8"))
                    h1_ids = {c["case_id"] for c in h1.get("cases", [])}
                    assert "TC-BAD-contradictory-approval" not in h1_ids, "contradictory approval case was not filtered!"

                    d_r = await orch.deliver(DeliverRequest(pid, "live-v1-r1", "ticket.created", "2026-12-19T10:10:00Z", {"event_id": "lv1", "ticket_id": "LT-1", "asset_id": "LA-1", "user_id": "LU-1", "amount_usd": 250}))
                    assert d_r.status == DeliveryStatus.HANDLED and d_r.served_by_version == "v1", d_r
                    d_r_dup = await orch.deliver(DeliverRequest(pid, "live-v1-r1", "ticket.created", "2026-12-19T10:10:00Z", {"event_id": "lv1", "ticket_id": "LT-1", "asset_id": "LA-1", "user_id": "LU-1", "amount_usd": 250}))
                    assert d_r_dup == d_r, "request_id replay mismatch"
                    d_def = await orch.deliver(DeliverRequest(pid, "live-v1-r2", "ticket.created", "2026-12-19T10:15:00Z", {"event_id": "lv2", "ticket_id": "LT-2", "asset_id": "LA-2", "user_id": "LU-2", "amount_usd": 350}))
                    assert d_def.status == DeliveryStatus.DEFERRED and d_def.served_by_version == "v1", d_def

                    app_id_v1 = mock.state["approvals"][-1]["approval_id"]

                    with mock.lock:
                        mock.change_mode = True
                    o2 = SubmitOrderRequest(
                        order_id="sim-pre-v2",
                        run_id="sim-pre-run",
                        kind=OrderKind.CHANGE,
                        product_id=pid,
                        client_name="Preflight Ops",
                        request_text="Lower approval threshold to $200 and shorten loan duration to 7 days.",
                        virtual_now="2026-12-19T11:00:00Z",
                        world=WorldCredentials(mcp_url=url, factory_token="fac-pre", app_token="app-pre"),
                    )
                    await orch.submit_order(o2)
                    st2 = await orch.wait_for_order("sim-pre-v2", timeout=45.0)
                    assert st2.state == OrderState.LIVE and st2.release and st2.release.version == "v2", f"v2 failed: {st2}"

                    d_app = await orch.deliver(DeliverRequest(pid, "live-v2-app", "approval.decided", "2026-12-19T11:03:00Z", {"event_id": "lv3", "approval_id": app_id_v1, "approved": True, "decision": "approved"}))
                    assert d_app.status == DeliveryStatus.HANDLED and d_app.served_by_version == "v2" and "LA-2" in d_app.summary, d_app

                    d_v2 = await orch.deliver(DeliverRequest(pid, "live-v2-r1", "ticket.created", "2026-12-19T11:05:00Z", {"event_id": "lv4", "ticket_id": "LT-3", "asset_id": "LA-3", "user_id": "LU-3", "amount_usd": 250}))
                    assert d_v2.status == DeliveryStatus.DEFERRED and d_v2.served_by_version == "v2", d_v2

                    d_old = await orch.deliver(DeliverRequest(pid, "live-v1-r1", "ticket.created", "2026-12-19T10:10:00Z", {"event_id": "lv1", "ticket_id": "LT-1", "asset_id": "LA-1", "user_id": "LU-1", "amount_usd": 250}))
                    assert d_old.served_by_version == "v1", d_old

                    await orch.runtime.shutdown_all()
                    return pid, {
                        "resets": mock.practice_resets,
                        "build_complete": len(mock.build_complete_calls),
                        "change_live": len(mock.change_live_calls),
                        "v1_cases": len(h1.get("cases", [])),
                        "app_id_v1": app_id_v1,
                    }

                _, stats = asyncio.run(run_flow())
                assert stats["build_complete"] == 1 and stats["change_live"] == 1 and stats["resets"] >= 2
                return (
                    "PASS",
                    f"v1({stats['v1_cases']} holdout)->v2 swap, state continuity ({stats['app_id_v1']} approved in v2), replays, notify hooks OK",
                )
        finally:
            mock.stop()

    rep.run_sync("RELAY", "KeepAliveRelayClient 503 retry & session", test_relay_client_resilience)
    rep.run_sync("WORLD", "WorldClient SimHours envelope/503/tools", test_world_client_simhours_quirks)
    rep.run_sync("TRAFFIC", "no v0 deferred miss poisoning", test_traffic_no_v0_cache)
    rep.run_sync("AUTH", "Standard Webhooks, Bearer & HMAC modes", test_auth_modes)
    rep.run_sync("BUILDER", "quote-escaping build check & retry", test_synthesizer_escaping_retry)
    rep.run_sync("CONTRACT", "SimHours probe & SLA checks", test_contract_probes)
    rep.run_sync("E2E-OFFLINE", "full v1->v2 SimHours-shaped pipeline", test_offline_e2e_pipeline)


def run_llm_pings(rep: PreflightReporter) -> None:
    from delivery_harness.config import HarnessSettings
    from delivery_harness.routing.router import ModelRouter

    s = HarnessSettings.from_env()
    router = ModelRouter(s)
    stages = ["discover", "plan", "implement", "verify_holdout", "runtime_extract"]
    tested: Dict[Tuple[str, str, bool], Tuple[str, str]] = {}

    for st in stages:
        ep = router.resolve_stage(st)
        key = (ep.base_url, ep.model_name, st in ("implement", "verify_holdout"))

        def make_fn(stage_name: str, endpoint: Any, cache_key: Tuple[str, str, bool]) -> Callable[[], Tuple[str, str]]:
            def _ping() -> Tuple[str, str]:
                if cache_key in tested:
                    return tested[cache_key][0], f"(cached) {tested[cache_key][1]}"
                if not endpoint.api_key or endpoint.model_name == "deterministic-synthesizer":
                    return "FAIL", f"no API key configured for stage={stage_name}"
                if endpoint.base_url == "google-genai":
                    comp = asyncio.run(router.complete(
                        stage_name,
                        system_prompt='Reply strictly with valid JSON: {"ok": true}',
                        user_prompt="ping",
                        max_tokens=128,
                        response_format={"type": "json_object"},
                    ))
                    res = ("PASS" if comp.text.strip() else "FAIL", f"model={comp.model} out={comp.text.strip()[:80]!r}")
                    tested[cache_key] = res
                    return res

                url = endpoint.base_url.rstrip("/")
                # if not url.endswith("/chat/completions"):
                #     url += "/chat/completions"
                payload: Dict[str, Any] = {
                    "model": endpoint.model_name,
                    "messages": [
                        {"role": "system", "content": 'Reply ONLY with raw JSON: {"ok":true}'},
                        {"role": "user", "content": "ping"},
                    ],
                    "max_tokens": 128,
                    "temperature": 0.0,
                }
                if "openrouter.ai" in url.lower():
                    payload["reasoning"] = {"enabled": False} if stage_name in ("implement", "verify_holdout") else {"effort": "low"}
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload).encode("utf-8"),
                    method="POST",
                    headers={
                        "Authorization": f"Bearer {endpoint.api_key}",
                        "Content-Type": "application/json",
                        "User-Agent": "verified-delivery-harness-preflight/1.0",
                    },
                )
                try:
                    with urllib.request.urlopen(req, timeout=30.0) as r:
                        data = json.loads(r.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    body = exc.read().decode("utf-8", errors="replace")[:320]
                    if "DEGRADED" in body:
                        res = ("FAIL", f"model={endpoint.model_name} PROVIDER DEGRADED (HTTP {exc.code}): {body}")
                    else:
                        res = ("FAIL", f"model={endpoint.model_name} HTTP {exc.code}: {body}")
                    tested[cache_key] = res
                    return res
                ch = (data.get("choices") or [{}])[0]
                msg = ch.get("message") or {}
                txt = (msg.get("content") or "").strip()
                fr = ch.get("finish_reason")
                if not txt:
                    res = ("WARN", f"model={endpoint.model_name} empty content (finish_reason={fr}); check reasoning/max_tokens")
                else:
                    res = ("PASS", f"model={endpoint.model_name} fr={fr} content={txt[:60]!r}")
                tested[cache_key] = res
                return res
            return _ping

        rep.run_sync("LLM", f"stage={st} ({ep.model_name})", make_fn(st, ep, key))


def run_relay_handshake_check(rep: PreflightReporter) -> None:
    """Safely runs initialize + tools/list ONLY against SIMHOURS_RELAY_URL (no inbox reads/acks)."""
    def _check() -> Tuple[str, str]:
        import relay_bridge
        relay_url = os.environ.get("SIMHOURS_RELAY_URL", "https://simhours.10academy.org/api/mcp/relay").strip()
        relay_key = os.environ.get("SIMHOURS_RELAY_KEY", "").strip()
        if not relay_key:
            return "SKIP", "SIMHOURS_RELAY_KEY not set"
        client = relay_bridge.KeepAliveRelayClient(relay_url, relay_key)
        client.connect()
        tools = sorted(client.tool_schemas.keys())
        expected = {"endpoint_inbox_next", "endpoint_reply", "endpoint_inbox_ack"}
        missing = sorted(expected - set(tools))
        if missing:
            return "FAIL", f"relay connected but missing expected tool(s): {missing} (got {tools})"
        return "PASS", f"handshake OK (no inbox polled/modified), tools={tools}"

    rep.run_sync("SIMHOURS-RELAY", "initialize + tools/list (read-only)", _check)


def run_live_server_probe(rep: PreflightReporter, server_url: str) -> None:
    """Probes an already-running local FrontDoorServer using configured auth secret."""
    from delivery_harness.config import HarnessSettings
    from delivery_harness.front_door.auth import build_auth_headers

    def _probe() -> Tuple[str, str]:
        s = HarnessSettings.from_env()
        base = server_url.rstrip("/")
        raw = json.dumps({"jsonrpc": "2.0", "id": "preflight-1", "method": "tools/call", "params": {"name": "describe", "arguments": {}}}).encode()
        hdrs = {"Content-Type": "application/json", **build_auth_headers(s.harness_auth_secret, raw, include_hmac=s.harness_require_hmac)}
        req = urllib.request.Request(f"{base}/mcp", data=raw, method="POST", headers=hdrs)
        t0 = time.perf_counter()
        with urllib.request.urlopen(req, timeout=5.0) as r:
            body = json.loads(r.read().decode("utf-8"))
        ms = (time.perf_counter() - t0) * 1000.0
        sc = (body.get("result") or {}).get("structuredContent") or {}
        assert sc.get("contract_version") == "1", f"unexpected describe={body}"
        status = "PASS" if ms <= 1500.0 else "WARN"
        return status, f"describe HTTP 200 ({ms:.0f}ms), version={sc.get('version')}"

    rep.run_sync("LIVE-SERVER", f"describe probe {server_url}", _probe)


def run_live_llm_pipeline(rep: PreflightReporter, *, with_change: bool, timeout_s: float) -> None:
    """Runs the FULL real-LLM pipeline against the local SimHours-shaped HTTP mock world."""
    def _run() -> Tuple[str, str]:
        from delivery_harness.config import HarnessSettings
        from delivery_harness.models import (
            DeliverRequest, DeliveryStatus, OrderKind, OrderState, SubmitOrderRequest, WorldCredentials,
        )
        from delivery_harness.orchestrator import DeliveryOrchestrator

        mock = SimHoursMockWorld(inject_503_once=False, inject_phase_closed=True)
        url = mock.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                tp = Path(td)
                base_s = HarnessSettings.from_env()
                assert base_s.default_llm_api_key, "DEFAULT_LLM_API_KEY must be set for --live-llm"
                settings = HarnessSettings(
                    harness_data_dir=tp / "data",
                    harness_repos_dir=tp / "data" / "repos",
                    harness_holdout_dir=tp / "data" / "holdout",
                    harness_ledger_db=tp / "data" / "ledger.db",
                    default_llm_base_url=base_s.default_llm_base_url,
                    default_llm_api_key=base_s.default_llm_api_key,
                    model_discovery=base_s.model_discovery,
                    model_planner=base_s.model_planner,
                    model_builder=base_s.model_builder,
                    model_examiner=base_s.model_examiner,
                    model_runtime_extractor=base_s.model_runtime_extractor,
                    examiner_llm_base_url=base_s.examiner_llm_base_url,
                    examiner_llm_api_key=base_s.examiner_llm_api_key,
                    gemini_api_key=base_s.gemini_api_key,
                    gemini_builder_model=base_s.gemini_builder_model,
                    harness_max_repair_attempts=base_s.harness_max_repair_attempts,
                    harness_max_discovery_questions=base_s.harness_max_discovery_questions,
                    debug=False,
                    dev_harness_reuse_cached_mold=False,
                    dev_implement_stage=False,
                )
                orch = DeliveryOrchestrator(settings)

                async def _exec() -> str:
                    o1 = SubmitOrderRequest(
                        order_id=f"live-pre-{uuid.uuid4().hex[:6]}",
                        run_id=f"live-pre-run-{uuid.uuid4().hex[:6]}",
                        kind=OrderKind.NEW_PRODUCT,
                        client_name="Preflight Equipment Co",
                        request_text=(
                            "Build an equipment loan operations app. Standard loans are 14 days; "
                            "hardware requests strictly above $300 need approval in #it-ops before calling assets_assign_loan; "
                            "schedule.overdue_check flags overdue items in #it-ops."
                        ),
                        virtual_now="2026-12-19T10:00:00Z",
                        world=WorldCredentials(mcp_url=url, factory_token="fac-live-pre", app_token="app-live-pre"),
                    )
                    sub1 = await orch.submit_order(o1)
                    st1 = await orch.wait_for_order(o1.order_id, timeout=timeout_s)
                    assert st1.state == OrderState.LIVE, f"v1 ended in {st1.state.value}/{st1.stage}: {st1.note}"
                    pid = sub1.product_id

                    d1 = await orch.deliver(DeliverRequest(
                        product_id=pid,
                        request_id="live-pre-deliv-1",
                        kind="ticket.created",
                        virtual_now="2026-12-19T10:15:00Z",
                        payload={
                            "event_id": "lp-evt-1",
                            "ticket_id": "LP-1",
                            "asset_id": "ASSET-1",
                            "user_id": "USER-1",
                            "amount_usd": 250,
                            "message": "Standard laptop loan $250 for 10 days",
                        },
                    ))
                    assert d1.status in (DeliveryStatus.HANDLED, DeliveryStatus.DEFERRED), f"unexpected d1={d1}"

                    d2 = await orch.deliver(DeliverRequest(
                        product_id=pid,
                        request_id="live-pre-deliv-2",
                        kind="ticket.created",
                        virtual_now="2026-12-19T10:20:00Z",
                        payload={
                            "event_id": "lp-evt-2",
                            "ticket_id": "LP-2",
                            "asset_id": "ASSET-2",
                            "user_id": "USER-2",
                            "amount_usd": 500,
                            "message": "High-value hardware loan $500",
                        },
                    ))
                    assert d2.status == DeliveryStatus.DEFERRED, f"expected deferred for $500, got {d2}"

                    info = f"v1 LIVE ({st1.release.notes if st1.release else ''}), $250={d1.status.value}, $500={d2.status.value}"

                    if with_change:
                        with mock.lock:
                            mock.change_mode = True
                        o2 = SubmitOrderRequest(
                            order_id=f"live-pre-chg-{uuid.uuid4().hex[:6]}",
                            run_id=o1.run_id,
                            kind=OrderKind.CHANGE,
                            product_id=pid,
                            client_name="Preflight Equipment Co",
                            request_text="Change approval threshold to strictly above $200 and loan window to 7 days.",
                            virtual_now="2026-12-19T11:00:00Z",
                            world=WorldCredentials(mcp_url=url, factory_token="fac-live-pre", app_token="app-live-pre"),
                        )
                        await orch.submit_order(o2)
                        st2 = await orch.wait_for_order(o2.order_id, timeout=timeout_s)
                        assert st2.state == OrderState.LIVE, f"v2 ended in {st2.state.value}/{st2.stage}: {st2.note}"
                        d3 = await orch.deliver(DeliverRequest(
                            product_id=pid,
                            request_id="live-pre-deliv-3",
                            kind="ticket.created",
                            virtual_now="2026-12-19T11:10:00Z",
                            payload={
                                "event_id": "lp-evt-3",
                                "ticket_id": "LP-3",
                                "asset_id": "ASSET-3",
                                "user_id": "USER-3",
                                "amount_usd": 250,
                                "message": "Laptop loan $250",
                            },
                        ))
                        assert d3.status == DeliveryStatus.DEFERRED and d3.served_by_version == "v2", f"expected v2 deferred for $250, got {d3}"
                        info += f" | v2 LIVE, $250={d3.status.value}"

                    await orch.runtime.shutdown_all()
                    return info

                detail = asyncio.run(_exec())
                return "PASS", detail
        finally:
            mock.stop()

    rep.run_sync("LIVE-LLM-E2E", "real models -> local SimHours-shaped world", _run)


def main() -> int:
    parser = argparse.ArgumentParser(description="Preflight test suite for SimHours delivery harness pipeline.")
    parser.add_argument("--fast", action="store_true", help="Run offline env + component + E2E checks (default).")
    parser.add_argument("--check-llm", action="store_true", help="Ping every configured MODEL_* endpoint.")
    parser.add_argument("--check-relay", action="store_true", help="Test SIMHOURS_RELAY_URL initialize + tools/list (read-only).")
    parser.add_argument("--live-llm", action="store_true", help="Run full real-LLM pipeline against local mock SimHours world.")
    parser.add_argument("--with-change", action="store_true", help="Include v1->v2 change order in --live-llm.")
    parser.add_argument("--live-timeout", type=float, default=600.0, help="Timeout per order in --live-llm (seconds).")
    parser.add_argument("--server-url", default="", help="Optional running harness base URL to probe (e.g. http://127.0.0.1:8080).")
    parser.add_argument("--all", action="store_true", help="Run --fast, --check-llm, --check-relay, and --live-llm.")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    _load_dotenv_into_env()
    rep = PreflightReporter(verbose=args.verbose)

    do_fast = args.fast or args.all or not (args.check_llm or args.check_relay or args.live_llm or args.server_url)
    do_llm = args.check_llm or args.all
    do_relay = args.check_relay or args.all
    do_live = args.live_llm or args.all

    print("Running SimHours pipeline preflight checks (isolated temp storage)...\n")
    run_env_checks(rep, strict_llm=(do_llm or do_live))

    if do_fast:
        print("\n[Offline Component & E2E Checks]")
        run_component_tests(rep)
    if args.server_url:
        print("\n[Running Harness Server Probe]")
        run_live_server_probe(rep, args.server_url)
    if do_llm:
        print("\n[Live LLM Endpoint Health Pings]")
        run_llm_pings(rep)
    if do_relay:
        print("\n[SimHours Relay Read-Only Handshake]")
        run_relay_handshake_check(rep)
    if do_live:
        print(f"\n[Live-LLM End-to-End Pipeline (timeout={args.live_timeout:.0f}s, with_change={args.with_change})]")
        run_live_llm_pipeline(rep, with_change=args.with_change, timeout_s=args.live_timeout)

    return rep.summary()


if __name__ == "__main__":
    sys.exit(main())