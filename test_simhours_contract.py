#!/usr/bin/env python3
"""End-to-end Sim Hours Contract Check test suite for Verified Delivery Harness.

Tests all 9 contract rules from the Sim Hours harness check:
  1. health            | describe      (fast non-blocking response <= 1.5s, even under load)
  2. answers           | describe      (valid contract schema & tool declarations)
  3. answers           | submit_order  (accepts new_product order & returns product_id immediately)
  4. answers           | order_status  (returns valid lifecycle state & release metadata)
  5. answers           | deliver       (routes live payload & returns status/summary)
  6. idempotent        | submit_order  (replaying identical order_id returns same product_id)
  7. idempotent        | deliver       (replaying identical request_id returns cached response)
  8. duplicate_message | deliver       (distinct request_id with identical payload text handled cleanly)
  9. change            | submit_order  (accepts kind="change" on existing product_id -> v2)

Usage:
  python3 test_simhours_contract.py --url http://127.0.0.1:8080
  python3 test_simhours_contract.py --url https://your-public-tunnel-url
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, Tuple


def load_dotenv_file(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def build_headers(secret: str, raw_body: bytes, require_hmac: bool = True) -> Dict[str, str]:
    headers: Dict[str, str] = {"Content-Type": "application/json"}
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
        if require_hmac:
            digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
            headers["X-SimHours-Signature"] = f"sha256={digest}"
    return headers


def _extract_mcp_payload(status: int, raw_text: str) -> Tuple[int, Dict[str, Any]]:
    if not raw_text.strip():
        return status, {"_empty_body": True}
    try:
        rpc_resp = json.loads(raw_text)
    except json.JSONDecodeError:
        return status, {"_raw_text": raw_text[:250]}

    if not isinstance(rpc_resp, dict):
        return status, {"_raw_json": rpc_resp}
    if "error" in rpc_resp:
        return 400, rpc_resp["error"]

    result = rpc_resp.get("result", rpc_resp)
    if isinstance(result, dict):
        if isinstance(result.get("structuredContent"), dict):
            return status, result["structuredContent"]
        content_list = result.get("content")
        if isinstance(content_list, list) and content_list:
            first = content_list[0]
            if isinstance(first, dict) and "text" in first:
                txt = str(first["text"]).strip()
                try:
                    parsed = json.loads(txt)
                    if isinstance(parsed, dict):
                        return status, parsed
                except Exception:
                    pass
                return status, {"text": txt, "isError": bool(result.get("isError", False))}
        return status, result
    return status, {"result": result}


class ContractCheckClient:
    def __init__(self, base_url: str, secret: str, require_hmac: bool = True) -> None:
        self.base_url = base_url.rstrip("/")
        self.secret = secret
        self.require_hmac = require_hmac

    def call_rest(
        self, tool_name: str, payload: Dict[str, Any], timeout: float = 10.0
    ) -> Tuple[int, Dict[str, Any], float]:
        raw = json.dumps(payload).encode("utf-8")
        headers = build_headers(self.secret, raw, self.require_hmac)
        req = urllib.request.Request(f"{self.base_url}/tools/{tool_name}", data=raw, method="POST", headers=headers)
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                text = resp.read().decode("utf-8", errors="replace")
                try:
                    return resp.status, json.loads(text), elapsed_ms
                except Exception:
                    return resp.status, {"_raw_text": text[:250]}, elapsed_ms
        except urllib.error.HTTPError as exc:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            err_text = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(err_text), elapsed_ms
            except Exception:
                return exc.code, {"_raw_error": err_text[:250]}, elapsed_ms

    def call_mcp(
        self, tool_name: str, arguments: Dict[str, Any], timeout: float = 10.0
    ) -> Tuple[int, Dict[str, Any], float]:
        rpc_payload = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
        raw = json.dumps(rpc_payload).encode("utf-8")
        headers = build_headers(self.secret, raw, self.require_hmac)
        req = urllib.request.Request(f"{self.base_url}/mcp", data=raw, method="POST", headers=headers)
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                raw_text = resp.read().decode("utf-8", errors="replace")
                status, body = _extract_mcp_payload(resp.status, raw_text)
                return status, body, elapsed_ms
        except urllib.error.HTTPError as exc:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            err_text = exc.read().decode("utf-8", errors="replace")
            status, body = _extract_mcp_payload(exc.code, err_text)
            return status, body, elapsed_ms


def run_suite(base_url: str, secret: str, require_hmac: bool, mcp_world_url: str, health_sla_ms: float) -> int:
    client = ContractCheckClient(base_url, secret, require_hmac)
    results: list[tuple[str, str, str, str]] = []
    suffix = uuid.uuid4().hex[:6]
    run_id = f"run-contract-{suffix}"
    order_v1 = f"ord-contract-{suffix}-1"
    order_v2 = f"ord-contract-{suffix}-2"
    world = {
        "mcp_url": mcp_world_url,
        "factory_token": "factory-token-contract-test",
        "app_token": "app-token-contract-test",
    }

    def record(rule: str, tool: str, passed: bool, detail: str) -> None:
        results.append((rule, tool, "PASS" if passed else "FAIL", detail))

    # 1. health | describe (must respond quickly without timing out)
    try:
        code_rest, _, ms_rest = client.call_rest("describe", {}, timeout=health_sla_ms / 1000.0)
        code_mcp, _, ms_mcp = client.call_mcp("describe", {}, timeout=health_sla_ms / 1000.0)
        ok = code_rest == 200 and code_mcp == 200 and max(ms_rest, ms_mcp) <= health_sla_ms
        record(
            "health",
            "describe",
            ok,
            f"REST={code_rest} ({ms_rest:.0f}ms), MCP={code_mcp} ({ms_mcp:.0f}ms), SLA<={health_sla_ms:.0f}ms",
        )
    except Exception as exc:
        record("health", "describe", False, f"timeout/error: {exc}")

    # 2. answers | describe
    try:
        code, body, ms = client.call_mcp("describe", {})
        tools = body.get("tools") or body.get("capabilities") or body.get("harnesses") or body
        has_contract = code == 200 and bool(tools) and "_raw_text" not in body
        record("answers", "describe", has_contract, f"HTTP {code} ({ms:.0f}ms), keys={list(body.keys())[:5]}")
    except Exception as exc:
        record("answers", "describe", False, str(exc))

    # 3. answers | submit_order (also fires concurrent describe to catch event-loop blocking!)
    product_id = ""
    submit_payload = {
        "order_id": order_v1,
        "run_id": run_id,
        "kind": "new_product",
        "client_name": "Acme Ops",
        "request_text": "Handle equipment loan requests within 14 days; escalate requests over $300.",
        "virtual_now": "2026-12-16T00:00:00Z",
        "world": world,
    }
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            fut_submit = pool.submit(client.call_mcp, "submit_order", submit_payload, 30.0)
            time.sleep(0.05)
            fut_health = pool.submit(client.call_mcp, "describe", {}, health_sla_ms / 1000.0)
            code_s, body_s, ms_s = fut_submit.result()
            code_h, _, ms_h = fut_health.result()
        product_id = str(body_s.get("product_id") or "")
        ok_s = code_s == 200 and bool(product_id) and code_h == 200 and ms_h <= health_sla_ms
        record(
            "answers",
            "submit_order",
            ok_s,
            f"HTTP {code_s} ({ms_s:.0f}ms), product_id={product_id}, concurrent_describe={code_h} ({ms_h:.0f}ms)",
        )
    except Exception as exc:
        record("answers", "submit_order", False, str(exc))

    # 6. idempotent | submit_order (same order_id must return identical product_id without error)
    try:
        code_dup, body_dup, ms_dup = client.call_mcp("submit_order", submit_payload, timeout=30.0)
        dup_pid = str(body_dup.get("product_id") or "")
        if not product_id and dup_pid:
            product_id = dup_pid
        ok_idem_s = code_dup == 200 and dup_pid == product_id and bool(product_id)
        record(
            "idempotent",
            "submit_order",
            ok_idem_s,
            f"HTTP {code_dup} ({ms_dup:.0f}ms), product_id={dup_pid} == {product_id}",
        )
    except Exception as exc:
        record("idempotent", "submit_order", False, str(exc))

    # 4. answers | order_status (poll up to 30s for v1 to go live)
    status_body: Dict[str, Any] = {}
    try:
        deadline = time.time() + 30.0
        code_st = 0
        ms_st = 0.0
        while time.time() < deadline:
            code_st, status_body, ms_st = client.call_mcp("order_status", {"order_id": order_v1})
            if status_body.get("state") in ("live", "failed"):
                break
            time.sleep(0.4)
        ok_st = code_st == 200 and status_body.get("state") == "live"
        record(
            "answers",
            "order_status",
            ok_st,
            f"HTTP {code_st} ({ms_st:.0f}ms), state={status_body.get('state')}, note={status_body.get('note')}",
        )
    except Exception as exc:
        record("answers", "order_status", False, str(exc))

    # 5. answers | deliver
    req_1 = f"req-{suffix}-1"
    deliver_payload_1 = {
        "product_id": product_id,
        "request_id": req_1,
        "kind": "ticket.created",
        "virtual_now": "2026-12-16T00:05:00Z",
        "payload": {"ticket_id": f"T-{suffix}-1", "message": "Requesting loaner laptop ($150)."},
    }
    first_deliver_body: Dict[str, Any] = {}
    try:
        code_d, first_deliver_body, ms_d = client.call_rest("deliver", deliver_payload_1)
        ok_d = (
            code_d == 200
            and first_deliver_body.get("request_id") == req_1
            and first_deliver_body.get("status") in ("handled", "deferred")
        )
        record(
            "answers",
            "deliver",
            ok_d,
            f"HTTP {code_d} ({ms_d:.0f}ms), body={first_deliver_body}",
        )
    except Exception as exc:
        record("answers", "deliver", False, str(exc))

    # 7. idempotent | deliver (replaying exact same request_id must return cached response)
    try:
        code_r, replay_body, ms_r = client.call_rest("deliver", deliver_payload_1)
        ok_idem_d = (
            code_r == 200
            and replay_body.get("request_id") == req_1
            and replay_body.get("status") == first_deliver_body.get("status")
            and replay_body.get("served_by_version") == first_deliver_body.get("served_by_version")
        )
        record("idempotent", "deliver", ok_idem_d, f"HTTP {code_r} ({ms_r:.0f}ms), body={replay_body}")
    except Exception as exc:
        record("idempotent", "deliver", False, str(exc))

    # 8. duplicate_message | deliver (new request_id, identical message payload)
    req_2 = f"req-{suffix}-2"
    deliver_payload_dup_msg = {
        "product_id": product_id,
        "request_id": req_2,
        "kind": "ticket.created",
        "virtual_now": "2026-12-16T00:06:00Z",
        "payload": {"ticket_id": f"T-{suffix}-1", "message": "Requesting loaner laptop ($150)."},
    }
    try:
        code_dm, dm_body, ms_dm = client.call_rest("deliver", deliver_payload_dup_msg)
        ok_dm = code_dm == 200 and dm_body.get("request_id") == req_2 and dm_body.get("status") in ("handled", "deferred")
        record("duplicate_message", "deliver", ok_dm, f"HTTP {code_dm} ({ms_dm:.0f}ms), body={dm_body}")
    except Exception as exc:
        record("duplicate_message", "deliver", False, str(exc))

    # 9. change | submit_order
    change_payload = {
        "order_id": order_v2,
        "run_id": run_id,
        "kind": "change",
        "product_id": product_id,
        "client_name": "Acme Ops",
        "request_text": "Policy update: lower approval threshold to $100 and window to 7 days.",
        "virtual_now": "2026-12-16T00:10:00Z",
        "world": world,
    }
    try:
        code_c, body_c, ms_c = client.call_rest("submit_order", change_payload, timeout=30.0)
        deadline = time.time() + 30.0
        st_c: Dict[str, Any] = {}
        while time.time() < deadline:
            _, st_c, _ = client.call_rest("order_status", {"order_id": order_v2})
            if st_c.get("state") in ("live", "failed"):
                break
            time.sleep(0.4)
        ver = (st_c.get("release") or {}).get("version")
        ok_c = code_c == 200 and st_c.get("state") == "live" and ver == "v2"
        record("change", "submit_order", ok_c, f"HTTP {code_c} ({ms_c:.0f}ms), state={st_c.get('state')}, version={ver}, resp={body_c}")
    except Exception as exc:
        record("change", "submit_order", False, str(exc))

    print(f"\n{'RULE':<20} {'TOOL':<15} {'RESULT':<8} DETAILS")
    print("-" * 100)
    failures = 0
    for rule, tool, status, detail in results:
        if status != "PASS":
            failures += 1
        print(f"{rule:<20} {tool:<15} {status:<8} {detail}")
    print("-" * 100)
    print(f"Passed {len(results) - failures}/{len(results)} checks.")
    return 1 if failures else 0


def main() -> None:
    load_dotenv_file(Path(".env"))
    parser = argparse.ArgumentParser(description="Run Sim Hours contract checks against the harness Front Door.")
    parser.add_argument("--url", default=f"http://127.0.0.1:{os.getenv('HARNESS_PORT', '8080')}", help="Front Door base URL")
    parser.add_argument("--secret", default=os.getenv("HARNESS_AUTH_SECRET", "my-secret-token"), help="Bearer/HMAC secret")
    parser.add_argument("--no-hmac", action="store_true", help="Disable X-SimHours-Signature header")
    parser.add_argument("--mcp-world-url", default="http://localhost:9000/mcp", help="Mock/SimHours world MCP URL")
    parser.add_argument("--health-sla-ms", type=float, default=1500.0, help="Max allowed latency for health|describe in ms")
    args = parser.parse_args()

    require_hmac = not args.no_hmac and os.getenv("HARNESS_REQUIRE_HMAC", "true").lower() in ("1", "true", "yes")
    sys.exit(run_suite(args.url, args.secret, require_hmac, args.mcp_world_url, args.health_sla_ms))


if __name__ == "__main__":
    main()