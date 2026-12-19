#!/usr/bin/env python3
"""Minimal zero-dependency MCP World Server (port 9000) for local testing."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE_LOCK = threading.Lock()

TOOL_SCHEMAS = [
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
                "due_date": {"type": "string", "description": "ISO-8601 UTC date or timestamp"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["asset_id", "user_id", "due_date"],
        },
    },
    {
        "name": "loans_list_active",
        "description": (
            "List active equipment loans. Returns {\"loans\": [{\"id\", \"asset_id\", "
            "\"user_id\", \"start_date\" (ISO-8601 UTC), \"loan_duration_days\" (int), \"status\"}]}."
        ),
        "annotations": {"readOnlyHint": True},
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "teamchat_request_approval",
        "description": "Post an approval request to a teamchat channel. Returns {\"approval_id\": str}.",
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

STATE = {
    "personas": [
        {"id": "ops_lead", "role": "IT Operations Director"},
        {"id": "finance_lead", "role": "Finance & Security Approver"},
    ],
    "answers": {
        "ops_lead": "Standard equipment loans are within 14 days. Run schedule.overdue_check daily using virtual_now to flag overdue items in #it-ops.",
        "finance_lead": "Any hardware request above $300 requires approval in #it-ops before provisioning. Pass idempotency_key on every mutating call.",
    },
    "event_kinds": [
        "ticket.created",
        "approval.decided",
        "schedule.overdue_check",
    ],
    "services": [tool["name"] for tool in TOOL_SCHEMAS],
    "loans": [],
    "approvals": [],
    "replies": [],
    "notes": [],
    "posts": [],
    "ticket_statuses": {},
    "idempotency_seen": {},
}


def handle_tool(name: str, args: dict) -> dict:
    with STATE_LOCK:
        if name == "view":
            return {
                "virtual_now": "2026-12-15T11:00:00Z",
                "personas": STATE["personas"],
                "event_kinds": STATE["event_kinds"],
                "services": STATE["services"],
            }
        if name == "ask_person":
            pid = args.get("persona_id", "")
            return {"answer": STATE["answers"].get(pid, "Follow standard policy and cite rule IDs.")}
        if name == "practice_reset":
            STATE["loans"].clear()
            STATE["approvals"].clear()
            STATE["replies"].clear()
            STATE["notes"].clear()
            STATE["posts"].clear()
            STATE["ticket_statuses"].clear()
            STATE["idempotency_seen"].clear()
            return {"ok": True}
        if name in ("mark_build_complete", "report_change_live"):
            return {"ok": True}

        idem = args.get("idempotency_key")
        if idem and idem in STATE["idempotency_seen"]:
            return STATE["idempotency_seen"][idem]

        res = {"ok": True}
        if name == "assets_assign_loan":
            STATE["loans"].append(dict(args))
        elif name == "loans_list_active":
            res = {"loans": list(STATE["loans"])}
        elif name == "teamchat_request_approval":
            app_id = f"APP-{len(STATE['approvals']) + 1}"
            STATE["approvals"].append({"approval_id": app_id, **args})
            res = {"approval_id": app_id}
        elif name == "teamchat_post":
            STATE["posts"].append(dict(args))
        elif name == "helpdesk_reply":
            STATE["replies"].append(dict(args))
        elif name == "helpdesk_note":
            STATE["notes"].append(dict(args))
        elif name == "helpdesk_set_status":
            tid = args.get("ticket_id", "")
            if not tid or args.get("status") is None:
                return {"ok": False, "error": "missing ticket_id or status"}
            STATE["ticket_statuses"][tid] = args["status"]

        if idem:
            STATE["idempotency_seen"][idem] = res
        return res


class McpWorldHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        rpc = json.loads(self.rfile.read(length).decode("utf-8"))
        rpc_id = rpc.get("id")
        method = rpc.get("method", "")
        params = rpc.get("params") or {}

        if method == "tools/list":
            resp = {"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": TOOL_SCHEMAS}}
        elif method == "tools/call":
            out = handle_tool(params.get("name", ""), params.get("arguments") or {})
            resp = {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(out)}],
                    "structuredContent": out,
                    "isError": False,
                },
            }
        else:
            resp = {"jsonrpc": "2.0", "id": rpc_id, "result": {"ok": True}}

        body = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", 9000), McpWorldHandler)
    print("Mock MCP World Server listening on http://0.0.0.0:9000/mcp")
    server.serve_forever()