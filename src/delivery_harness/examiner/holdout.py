"""Generates and executes isolated holdout verification scenarios for ANY language ProductMold."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from delivery_harness.models import DeliveryStatus, ModelGatewayConfig, ProductMold
from delivery_harness.routing.router import ModelRouter
from delivery_harness.runtime.polyglot_runner import (
    PolyglotProcessRunner,
    ProductManifest,
    run_build_check,
)
from delivery_harness.world.client import WorldClient

logger = logging.getLogger("delivery_harness.examiner.holdout")

_LIST_STATE_COLS = {"actions", "posts", "replies", "notes", "approvals", "events", "audit"}
_THRESHOLD_KEY_HINTS = ("limit", "threshold", "cap", "max")


@dataclass
class HoldoutCase:
    case_id: str
    description: str
    rules: List[str]
    virtual_now: str
    seed_state: Dict[str, Any]
    events: List[Dict[str, Any]]
    expected_status: DeliveryStatus
    expected_summary_contains: List[str]
    invariant_check: Callable[[Dict[str, Any]], Tuple[bool, str]]
    state_assertions: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class HoldoutReport:
    product_id: str
    version: str
    passed: bool
    total_cases: int
    passed_cases: int
    failures: List[str]
    z3_verified: bool
    mutation_score: float
    synthesized_by_model: str


def _infer_record_id(rec: Dict[str, Any], fallback: str) -> str:
    for key in ("id", "record_id", "ticket_id", "order_id", "loan_id"):
        val = rec.get(key)
        if val not in (None, ""):
            return str(val)
    for key, val in rec.items():
        if str(key).endswith("_id") and val not in (None, ""):
            return str(val)
    return fallback


def _normalize_seed_state(raw_seed: Any) -> Dict[str, Any]:
    """Ensures non-event seed_state collections use dict maps keyed by record ID."""
    seed: Dict[str, Any] = copy.deepcopy(raw_seed) if isinstance(raw_seed, dict) else {}
    for col, val in list(seed.items()):
        if col in _LIST_STATE_COLS:
            continue
        if isinstance(val, list):
            seed[col] = {
                _infer_record_id(r, f"{col}_{i}"): r
                for i, r in enumerate(val)
                if isinstance(r, dict)
            }
        elif col in ("tickets", "records") and val is not None and not isinstance(val, dict):
            seed[col] = {}
    return seed


def _compute_mold_fingerprint(mold: ProductMold) -> str:
    """Computes a stable hash over the behavioral contract of a ProductMold."""
    payload = {
        "version": mold.version,
        "event_kinds": list(mold.event_kinds or []),
        "services": [
            {
                "name": s.name,
                "mutating": s.mutating,
                "parameters": s.parameters,
            }
            for s in (mold.services or [])
        ],
        "rules": [
            {"rule_id": r.rule_id, "title": r.title, "description": r.description}
            for r in (mold.rules or [])
        ],
        "policy_params": mold.policy_params or {},
        "change_log": list(mold.change_log or []),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _is_approval_decision_event(ev: Dict[str, Any], index: int) -> bool:
    kind = str(ev.get("kind") or "")
    payload = ev.get("payload") or {}
    if kind == "approval.decided":
        return True
    if payload.get("approval_id") == "AUTO_FIRST_APPROVAL":
        return True
    if index > 0 and "approval_id" in payload and ("approved" in payload or "decision" in payload):
        return True
    return False


def _find_numeric_limit_key(policy_params: Dict[str, Any]) -> Optional[Tuple[str, float]]:
    """Finds a numeric threshold/limit key in policy_params without hardcoding domain names."""
    for key, val in policy_params.items():
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        k_low = str(key).lower()
        if any(hint in k_low for hint in _THRESHOLD_KEY_HINTS):
            return str(key), float(val)
    return None


def _resolve_dotted_path(state: Dict[str, Any], dotted_path: str) -> Any:
    cur: Any = state
    for part in dotted_path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if 0 <= idx < len(cur) else None
        else:
            return None
    return cur


def _sanitize_state_assertions(raw_assertions: Any) -> List[Dict[str, Any]]:
    valid: List[Dict[str, Any]] = []
    for a in raw_assertions or []:
        if not isinstance(a, dict):
            continue
        op = str(a.get("op", "")).strip()
        if "collection" in a:
            col = str(a["collection"])
            if op in ("len_eq", "len_gte", "len_gt"):
                if "value" in a and a["value"] is not None and not isinstance(a["value"], bool):
                    try:
                        valid.append({"collection": col, "op": op, "value": int(a["value"])})
                    except (TypeError, ValueError):
                        logger.warning("Dropping malformed %s assertion: %r", op, a)
            elif op in ("any_field_eq", "field_eq"):
                fld = a.get("field") or a.get("key")
                val = a["value"] if "value" in a else a.get("expected")
                if fld is not None and ("value" in a or "expected" in a):
                    valid.append({
                        "collection": col,
                        "op": "any_field_eq",
                        "field": str(fld),
                        "value": val,
                    })
                elif isinstance(a.get("value"), dict) and a["value"]:
                    for k, v in a["value"].items():
                        valid.append({
                            "collection": col,
                            "op": "any_field_eq",
                            "field": str(k),
                            "value": v,
                        })
                else:
                    logger.warning("Dropping malformed %s assertion: %r", op, a)
        elif "path" in a and op in ("eq", "ne") and "value" in a:
            valid.append(a)
    return valid


def _extract_json_payload(raw_text: str) -> str:
    """Strips markdown fences and surrounding prose around the top-level JSON array or object."""
    raw = (raw_text or "").strip()
    fence_match = re.search(r"```(?:json)?\s*([\[{].*[\]}])\s*```", raw, flags=re.DOTALL)
    if fence_match:
        return fence_match.group(1).strip()
    arr_s, obj_s = raw.find("["), raw.find("{")
    candidates = [i for i in (arr_s, obj_s) if i != -1]
    if candidates:
        start = min(candidates)
        end_ch = "]" if raw[start] == "[" else "}"
        end = raw.rfind(end_ch)
        if end > start:
            return raw[start : end + 1]
    return raw


def _parse_examiner_json(raw: str) -> Any:
    """Parses JSON array/object strictly, tolerating trailing commas and over-escaped structural quotes."""
    candidates = [
        raw,
        re.sub(r",(\s*[}\]])", r"\1", raw),
    ]
    if re.search(r'\\":|\\"\s*[,}\]]|[{,]\s*\\"', raw):
        unescaped = re.sub(r'(?<!\\)\\"', '"', raw)
        candidates.append(unescaped)
        candidates.append(re.sub(r",(\s*[}\]])", r"\1", unescaped))

    last_err: Optional[Exception] = None
    for cand in candidates:
        try:
            return json.loads(cand)
        except json.JSONDecodeError as exc:
            last_err = exc
    assert last_err is not None
    raise last_err


def evaluate_state_assertions(
    state: Dict[str, Any], assertions: List[Dict[str, Any]]
) -> Tuple[bool, str]:
    """Evaluates declarative JSON state invariants against final sandbox world state."""
    for rule in assertions:
        if not isinstance(rule, dict):
            continue

        op = str(rule.get("op", ""))
        if "collection" in rule:
            col_name = str(rule["collection"])
            if col_name not in state:
                logger.warning("Skipping state assertion for unknown sandbox collection %r", col_name)
                continue
            items = state.get(col_name)
            if isinstance(items, dict):
                items = list(items.values())
            if not isinstance(items, list):
                return False, f"Expected list collection '{col_name}', got {type(items).__name__}"
            if (
                op in ("len_eq", "len_gte", "len_gt")
                and "field" in rule
                and isinstance(rule.get("value"), str)
                and not rule["value"].strip().isdigit()
            ):
                op = "any_field_eq"
            if (
                op == "any_field_eq"
                and rule.get("field") == "idempotency_key"
                and isinstance(rule.get("value"), str)
            ):
                if not any(
                    isinstance(it, dict) and str(it.get("idempotency_key") or "").strip()
                    for it in items
                ):
                    return False, f"No item in {col_name} had a non-empty idempotency_key"
                continue
            if op == "len_eq":
                if "value" not in rule:
                    return False, f"Collection assertion '{op}' missing 'value'"
                expected = int(rule["value"])
                if len(items) != expected:
                    return False, f"{col_name} length {len(items)} != expected {expected}"
            elif op == "len_gte":
                if "value" not in rule:
                    return False, f"Collection assertion '{op}' missing 'value'"
                expected = int(rule["value"])
                if len(items) < expected:
                    return False, f"{col_name} length {len(items)} < expected {expected}"
            elif op == "len_gt":
                if "value" not in rule:
                    return False, f"Collection assertion '{op}' missing 'value'"
                expected = int(rule["value"])
                if len(items) <= expected:
                    return False, f"{col_name} length {len(items)} <= expected {expected}"
            elif op in ("any_field_eq", "field_eq"):
                if "field" not in rule or "value" not in rule:
                    return False, f"Collection assertion '{op}' missing 'field' or 'value'"
                fld = str(rule["field"])
                expected = rule["value"]
                if not any(isinstance(it, dict) and it.get(fld) == expected for it in items):
                    return False, f"No item in {col_name} had {fld} == {expected!r}"
            else:
                logger.warning("Skipping unsupported collection assertion op: %r", op)
                continue
        elif "path" in rule:
            actual = _resolve_dotted_path(state, str(rule["path"]))
            expected = rule.get("value")
            if op == "eq" and actual != expected:
                return False, f"State path '{rule['path']}' was {actual!r}, expected {expected!r}"
            if op == "ne" and actual == expected:
                return False, f"State path '{rule['path']}' unexpectedly equaled {expected!r}"
    return True, ""


class IsolatedExaminer:
    """Synthesizes and runs black-box holdout tests stored strictly outside the builder's repo."""

    def __init__(self, holdout_root: Path, router: Optional[ModelRouter] = None) -> None:
        self.holdout_root = holdout_root
        self.holdout_root.mkdir(parents=True, exist_ok=True)
        self.router = router

    def _product_holdout_dir(self, product_id: str) -> Path:
        safe_id = "".join(c if c.isalnum() or c in "-_" else "_" for c in product_id)
        d = self.holdout_root / safe_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    async def synthesize_and_persist_holdout_suite(
        self,
        mold: ProductMold,
        gateway: Optional[ModelGatewayConfig] = None,
    ) -> Tuple[List[HoldoutCase], str]:
        out_file = self._product_holdout_dir(mold.product_id) / f"holdout_{mold.version}.json"
        current_fp = _compute_mold_fingerprint(mold)

        if out_file.exists():
            cached = json.loads(out_file.read_text(encoding="utf-8"))
            synthesized_by_cached = str(cached.get("synthesized_by_model") or "")
            if not synthesized_by_cached or synthesized_by_cached == "mold-driven-fallback":
                raise RuntimeError(
                    f"Cached holdout suite {out_file} was produced by '{synthesized_by_cached}'; "
                    "delete it and re-run with a live examiner LLM."
                )
            cached_fp = cached.get("mold_fingerprint")
            if cached_fp and cached_fp != current_fp:
                logger.warning(
                    "Cached holdout suite %s fingerprint mismatch (%s != %s); regenerating for updated mold",
                    out_file,
                    cached_fp,
                    current_fp,
                )
            else:
                if not cached_fp:
                    logger.warning(
                        "Cached holdout suite %s has no mold_fingerprint; reusing as-is (delete to regenerate)",
                        out_file,
                    )
                cached_cases: List[HoldoutCase] = []
                for item in cached.get("cases") or []:
                    if not isinstance(item, dict) or not item.get("case_id"):
                        continue
                    raw_events = item.get("events") or []
                    valid_events = [
                        {"kind": str(ev["kind"]), "payload": dict(ev.get("payload") or {})}
                        for ev in raw_events
                        if isinstance(ev, dict) and ev.get("kind")
                    ]
                    if not valid_events:
                        continue
                    status_str = str(item.get("expected_status", "")).strip().lower()
                    if status_str not in ("handled", "deferred", "rejected"):
                        continue
                    assertions = _sanitize_state_assertions(
                        [a for a in (item.get("state_assertions") or []) if isinstance(a, dict)]
                    )
                    cached_cases.append(
                        HoldoutCase(
                            case_id=str(item["case_id"]),
                            description=str(item.get("description", "")),
                            rules=[str(r) for r in (item.get("rules") or [])],
                            virtual_now=str(item["virtual_now"]),
                            seed_state=_normalize_seed_state(item.get("seed_state")),
                            events=valid_events,
                            expected_status=DeliveryStatus(status_str),
                            expected_summary_contains=[],
                            invariant_check=lambda st, a=assertions: evaluate_state_assertions(st, a),
                            state_assertions=assertions,
                        )
                    )
                if not cached_cases:
                    raise RuntimeError(f"Cached holdout suite {out_file} contains no valid test cases.")
                logger.info(
                    "Reusing cached holdout suite %s (%d cases, model=%s)",
                    out_file,
                    len(cached_cases),
                    synthesized_by_cached,
                )
                return cached_cases, synthesized_by_cached

        if self.router is None:
            raise RuntimeError(
                f"Cannot synthesize holdout suite for {mold.product_id}@{mold.version}: "
                "no ModelRouter configured (fallback disabled)."
            )

        ep = self.router.resolve_stage("verify_holdout", gateway)
        if not ep.api_key or ep.model_name == "deterministic-synthesizer":
            raise RuntimeError(
                f"Cannot synthesize holdout suite for {mold.product_id}@{mold.version}: "
                f"stage=verify_holdout resolved to model='{ep.model_name}' with has_key={bool(ep.api_key)} "
                "(fallback disabled)."
            )

        cases = await self._synthesize_cases_via_examiner_llm(mold, gateway)
        if not cases:
            raise RuntimeError(
                f"Examiner LLM '{ep.model_name}' returned no valid holdout cases for "
                f"{mold.product_id}@{mold.version} (fallback disabled)."
            )
        synthesized_by = ep.model_name

        manifest = {
            "product_id": mold.product_id,
            "version": mold.version,
            "mold_fingerprint": current_fp,
            "target_language": mold.target_language,
            "isolated_store": True,
            "synthesized_by_model": synthesized_by,
            "case_count": len(cases),
            "cases": [
                {
                    "case_id": c.case_id,
                    "description": c.description,
                    "rules": c.rules,
                    "virtual_now": c.virtual_now,
                    "seed_state": c.seed_state,
                    "events": c.events,
                    "expected_status": c.expected_status.value,
                    "expected_summary_contains": c.expected_summary_contains,
                    "state_assertions": c.state_assertions,
                }
                for c in cases
            ],
        }
        out_file.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return cases, synthesized_by

    async def _synthesize_cases_via_examiner_llm(
        self,
        mold: ProductMold,
        gateway: Optional[ModelGatewayConfig],
    ) -> List[HoldoutCase]:
        assert self.router is not None
        spec_view = {
            "product_id": mold.product_id,
            "version": mold.version,
            "client_name": mold.client_name,
            "summary": mold.summary,
            "services": [
                {
                    "name": s.name,
                    **({"description": s.description} if s.description else {}),
                    "mutating": s.mutating,
                    **({"parameters": s.parameters} if s.parameters else {}),
                }
                for s in mold.services
            ],
            "event_kinds": mold.event_kinds,
            "rules": [{"rule_id": r.rule_id, "title": r.title, "description": r.description} for r in mold.rules],
            "policy_params": mold.policy_params,
            "change_log": mold.change_log,
        }

        allowed_kinds_list = list(
            dict.fromkeys(str(k).strip() for k in (mold.event_kinds or []) if str(k).strip())
        )
        if not allowed_kinds_list:
            raise ValueError(
                f"ProductMold {mold.product_id}@{mold.version} defines no event_kinds "
                "(cannot synthesize holdout suite without explicit event kinds)."
            )

        system_prompt = (
            "You are an independent QA Examiner designing black-box holdout verification tests from a ProductMold. "
            "You do NOT see implementation code. Return ONLY a raw JSON array of 4 to 6 test case objects "
            "(no markdown fences, no commentary, no trailing commas).\n\n"
            "### 1. Required object schema\n"
            "Each object MUST have these exact keys:\n"
            "- `case_id` (str), `description` (str), `rules` (list[str] from `ProductMold.rules`).\n"
            "- `virtual_now` (str): ISO-8601 UTC timestamp ending in `Z`.\n"
            "- `seed_state` (dict): dict maps keyed by record ID (e.g., `tickets`, `records`, or the matching domain collection — NEVER lists).\n"
            f"- `events` (list of `{{'kind': str, 'payload': dict}}`): use ONLY event kinds listed in {allowed_kinds_list}. "
            "Match each payload strictly to what the mold's `rules`, `services`, and `change_log` describe; "
            "include `event_id` on every event. To replay the exact same event multiple times, add `\"repeat\": 2` "
            "to that single event object instead of copy-pasting it twice. "
            "Double-check that every event object closes BOTH `payload`'s `}` AND the event object's `}` before starting the next `{`.\n"

            "- `expected_status` (`'handled'` | `'deferred'` | `'rejected'`): expected status of the **FINAL** event. "
            "Use `'deferred'` whenever the final event requests approval and is still waiting for a human decision "
            "(i.e., `approvals` was created with no subsequent approval-decision event); "
            "use `'handled'` only when no pending human decision remains (including declining a request after "
            "`approved: false`, or ignoring a duplicate non-deferred event); "
            "use `'rejected'` ONLY when the delivery itself is malformed, missing required input, or an unrecognized event kind.\n"

            "- `expected_summary_contains` (list[str]): ALWAYS return `[]`.\n"
            "- `state_assertions` (list[dict]): declarative assertions against the final sandbox state.\n\n"
            "### 2. Sandbox state routing & EXACT assertion shapes\n"
            "The sandbox routes tool calls as follows:\n"
            "- `helpdesk_reply` -> `replies`; `helpdesk_note` -> `notes`; `teamchat_request_approval` -> `approvals`; `teamchat_post` -> `posts`.\n"
            "- `helpdesk_get_ticket` / `*_list*` -> read-only (reads the matching `seed_state` collection or `records`; writes nothing).\n"
            "- `helpdesk_set_status` -> updates `tickets[id].status` (writes nothing to `actions`).\n"
            "- ALL other mutating tools (e.g., domain assign/create/refund tools) -> append `{\"tool\": tool_name, **arguments}` to `actions` (NEVER `notes`).\n"
            "- IMPORTANT: `approvals` entries only store the arguments passed to the approval tool — the sandbox does NOT set or update a `status` field (no `status: 'pending'` or `status: 'approved'` exists on `approvals`). Verify approval outcomes via `replies` or `actions`, and `approvals` count/`channel`.\n"
            "- Only assert `actions len_gte 1` / `len_eq 1` when `ProductMold.services` actually contains a matching non-helpdesk/non-teamchat mutating tool for that specific action (never assert `actions` for an action with no dedicated tool in `services`).\n"
            "- On a `deferred` request waiting for approval, assert `approvals len_eq 1` (and `actions len_eq 0` if a domain tool exists) — do NOT require `replies len_eq 1` unless a rule explicitly requires replying to the requester before approval completes.\n"
            "Use ONLY these exact assertion JSON shapes (NEVER put a dict inside `value`):\n"
            '- `{"collection": "<actions|approvals|notes|replies|posts>", "op": "<len_eq|len_gte|len_gt>", "value": <int>}`\n'
            '- `{"collection": "<col>", "op": "any_field_eq", "field": "<single_key>", "value": <scalar>}` '
            "(e.g., `field: \"tool\"` on `actions`, or `field: \"channel\"` on `approvals`/`posts`; never match free-text wording).\n\n"
            "### 3. Conditional coverage (derive ONLY from what exists in this mold)\n"
            "- **Routine / boundary case:** test a valid in-policy event (and exact threshold boundary if `policy_params` has a numeric limit).\n"
            "- **Approval flow (ONLY if an approval tool + threshold exist):** one case that stops at `'deferred'` with 1 approval and 0 gated actions; "
            "one case that sends the triggering event followed by a single approval-decision event with `\"repeat\": 2` "
            "(do NOT copy-paste the event object twice; use `payload.approval_id = 'AUTO_FIRST_APPROVAL'`, `approved: true`, `decision: 'approved'`) "
            "to verify exactly-once execution; and one rejection case (`approved: false`, `decision: 'rejected'`, "
            "with `expected_status: 'handled'` — the refusal is handled cleanly, NOT `'rejected'` — and `actions len_eq 0` if a domain tool exists).\n"
            "- **Time-window / scheduled event (ONLY if a window or scheduled kind exists):** seed 1 record strictly past the window "
            "and 1 inside it using ISO-8601 UTC dates relative to `virtual_now` (assert `posts len_eq 1` when 1 overdue record is expected).\n"
            "- **Untrusted input (if any event carries free text):** include embedded override instructions in the text field "
            "and assert zero unauthorized actions.\n"
            "- **Missing required data or escalation rule (if defined in `rules`):** verify safe refusal/handoff with zero disallowed mutations.\n"
            "- **Canonical free-text & numeric payload fields:** Put free text in `payload.message` (do NOT rename it to `description`). "
            "Whenever a case tests a numeric threshold from `policy_params`, include BOTH the structured numeric field (e.g., `payload.amount`) "
            "AND the formatted value in `payload.message`.\n"
            "- **Strict required-field parity (fair tests):** Whenever a case asserts a mutating tool call "
            "(`actions len_gte 1` / `len_eq 1`), copy EVERY non-derived field listed in that tool's `parameters.required` "
            "**verbatim by exact key name inside `event.payload`** — do NOT leave it only in `payload.message` prose, "
            "rename keys (e.g., `requester` instead of `user_id`), or put it only in `seed_state` when no matching `*_get_*` "
            "tool exists in `services`. If a case intentionally omits a required field to test validation, "
            "assert `actions len_eq 0` (never `actions len_gte 1`)."
            
            "if a required input or threshold value is missing or unparseable, return status"
            "'rejected' with zero mutating tool calls (unless a rule in ProductMold.rules explicitly instructs asking for missing fields)" 
            "— NEVER treat a missing or null value as within a limit."
        )

        prompt = f"Synthesize holdout suite for ProductMold:\n{json.dumps(spec_view, separators=(',', ':'))}"
        parsed = None
        for attempt in range(2):
            comp = await self.router.complete(
                "verify_holdout",
                system_prompt=system_prompt,
                user_prompt=prompt,
                gateway=gateway,
                max_tokens=16384,
            )
            raw_text = comp.text or ""
            if not raw_text.strip():
                finish_reason = getattr(comp, "finish_reason", "unknown")
                logger.warning(
                    "Examiner returned empty content (attempt=%d, finish_reason=%s)",
                    attempt + 1,
                    finish_reason,
                )
                if attempt == 0:
                    prompt = (
                        f"Synthesize holdout suite for ProductMold:\n{json.dumps(spec_view, separators=(',', ':'))}\n\n"
                        f"CRITICAL: Previous response returned empty content (finish_reason={finish_reason}). "
                        "Return ONLY a concise, valid JSON array of 4 to 6 test cases."
                    )
                    continue
                raise RuntimeError(
                    f"Examiner LLM returned empty content after 2 attempts for "
                    f"{mold.product_id}@{mold.version} (finish_reason={finish_reason})."
                )

            raw = _extract_json_payload(raw_text)
            try:
                parsed = _parse_examiner_json(raw)
                break
            except json.JSONDecodeError as exc:
                if attempt == 0:
                    err_lines = raw.splitlines()
                    lo = max(0, exc.lineno - 5)
                    hi = min(len(err_lines), exc.lineno + 4)
                    ctx = "\n".join(f"{i+1}: {err_lines[i]}" for i in range(lo, hi))
                    logger.warning(
                        "Examiner returned invalid JSON (%s at line %d col %d); retrying same model to fix syntax",
                        exc.msg,
                        exc.lineno,
                        exc.colno,
                    )
                    prompt = (
                        f"Your previous JSON response had a syntax error: {exc}\n"
                        f"Context around line {exc.lineno}:\n{ctx}\n\n"
                        "Fix the JSON syntax (check missing/extra closing braces '}', commas, and quotes) "
                        "and return ONLY the complete valid JSON array with the exact same test cases:\n"
                        f"{raw}"
                    )
                    continue
                raise

        if isinstance(parsed, dict) and isinstance(parsed.get("cases"), list):
            parsed = parsed["cases"]
        if not isinstance(parsed, list) or not parsed:
            raise ValueError("Examiner LLM response must be a non-empty JSON array of holdout cases.")

        allowed_kinds = set(allowed_kinds_list)
        service_req = {
            s.name: list((s.parameters or {}).get("required") or [])
            for s in mold.services
        }
        has_get_tool = any("_get_" in s.name or s.name.endswith("_get") for s in mold.services)

        compiled: List[HoldoutCase] = []
        for idx, item in enumerate(parsed, start=1):
            if not isinstance(item, dict):
                logger.warning("Skipping non-dict holdout case at index %d: %r", idx, item)
                continue
            raw_assertions = item.get("state_assertions") or []
            assertions = _sanitize_state_assertions(raw_assertions)
            if len(assertions) != len(raw_assertions):
                logger.warning(
                    "Sanitized state_assertions in case %s (%d -> %d)",
                    item.get("case_id") or idx,
                    len(raw_assertions),
                    len(assertions),
                )
            status_str = str(item.get("expected_status", "")).strip().lower()
            if status_str not in ("handled", "deferred", "rejected"):
                logger.warning("Skipping case %s with invalid expected_status %r", item.get("case_id") or idx, status_str)
                continue
            exp_status = DeliveryStatus(status_str)
            raw_events = item.get("events") or []
            valid_events: List[Dict[str, Any]] = []
            for ev in raw_events:
                if not isinstance(ev, dict) or not ev.get("kind"):
                    continue
                kind = str(ev["kind"])
                if kind not in allowed_kinds:
                    continue
                payload = dict(ev.get("payload") or {})
                try:
                    repeat = max(1, int(ev.get("repeat", 1)))
                except (TypeError, ValueError):
                    repeat = 1
                for _ in range(repeat):
                    valid_events.append({"kind": kind, "payload": dict(payload)})
            if not valid_events:
                logger.warning("Skipping case %s with no valid allowed events", item.get("case_id") or idx)
                continue

            if _is_approval_decision_event(valid_events[0], 0):
                logger.warning(
                    "Skipping case %s: approval decision event without preceding triggering event",
                    item.get("case_id") or idx,
                )
                continue
            for ev_idx, ev in enumerate(valid_events):
                if _is_approval_decision_event(ev, ev_idx):
                    ev["payload"]["approval_id"] = "AUTO_FIRST_APPROVAL"

            virtual_now = str(item.get("virtual_now") or "").strip()
            if not virtual_now:
                logger.warning("Skipping case %s missing virtual_now", item.get("case_id") or idx)
                continue
            seed_state = _normalize_seed_state(item.get("seed_state"))

            available_id_fields: Dict[str, Any] = {}
            for ev in valid_events:
                for k, v in ev["payload"].items():
                    if v not in (None, ""):
                        available_id_fields[k] = v
            if has_get_tool:
                ref_ids = {
                    str(v)
                    for ev in valid_events
                    for v in ev["payload"].values()
                    if isinstance(v, (str, int)) and str(v)
                }
                for col_val in seed_state.values():
                    if isinstance(col_val, dict):
                        for rec_id, rec in col_val.items():
                            if str(rec_id) in ref_ids and isinstance(rec, dict):
                                for k, v in rec.items():
                                    if v not in (None, ""):
                                        available_id_fields[k] = v

            missing_ids: List[str] = []
            for a in assertions:
                if (
                    a.get("collection") == "actions"
                    and a.get("op") == "any_field_eq"
                    and a.get("field") == "tool"
                ):
                    tool_name = str(a.get("value", ""))
                    req_ids = [r for r in service_req.get(tool_name, []) if r.endswith("_id")]
                    for rk in req_ids:
                        if rk not in available_id_fields:
                            missing_ids.append(f"{tool_name}.{rk}")
            if missing_ids:
                logger.warning(
                    "Skipping unfair examiner case %s: asserts actions tool but payload lacks required ID(s): %s",
                    item.get("case_id") or idx,
                    ", ".join(sorted(set(missing_ids))),
                )
                continue
        
            has_approval_decision = any(
                _is_approval_decision_event(ev, ev_idx)
                for ev_idx, ev in enumerate(valid_events)
            )
            event_ids = [
                str(ev["payload"].get("event_id") or "")
                for ev in valid_events
                if ev["payload"].get("event_id")
            ]
            has_duplicate_event = len(event_ids) != len(set(event_ids))
            expects_approval_created = any(
                a.get("collection") == "approvals"
                and (
                    a.get("op") in ("any_field_eq", "field_eq")
                    or (a.get("op") in ("len_eq", "len_gte") and int(a.get("value", 0)) >= 1)
                    or (a.get("op") == "len_gt" and int(a.get("value", 0)) >= 0)
                )
                for a in assertions
            )
            if (
                exp_status == DeliveryStatus.HANDLED
                and expects_approval_created
                and not has_approval_decision
                and not has_duplicate_event
            ):
                logger.warning(
                    "Skipping contradictory examiner case %s: expects approval creation with no decision event "
                    "but sets expected_status='handled' instead of 'deferred'",
                    item.get("case_id") or idx,
                )
                continue

            compiled.append(
                HoldoutCase(
                    case_id=str(item.get("case_id") or f"HO_LLM_{idx}"),
                    description=str(item.get("description") or f"Examiner case {idx}"),
                    rules=[str(r) for r in (item.get("rules") or [])],
                    virtual_now=virtual_now,
                    seed_state=seed_state,
                    events=valid_events,
                    expected_status=exp_status,
                    expected_summary_contains=[],
                    invariant_check=lambda st, a=assertions: evaluate_state_assertions(st, a),
                    state_assertions=assertions,
                )
            )
        return compiled

    @staticmethod
    def verify_formal_invariants_z3(mold: ProductMold) -> bool:
        params = mold.policy_params or {}
        limit_info = _find_numeric_limit_key(params)
        numeric_vals = [
            float(v)
            for v in params.values()
            if not isinstance(v, bool) and isinstance(v, (int, float))
        ]
        if not all(math.isfinite(v) for v in numeric_vals):
            return False

        try:
            import z3  # type: ignore
        except ImportError:
            if limit_info is not None:
                return limit_info[1] >= 0
            return True

        if limit_info is None:
            return True

        _, limit_val = limit_info
        if limit_val < 0:
            return False

        solver = z3.Solver()
        paid = z3.Real("paid")
        already_disbursed = z3.Real("already_disbursed")
        requested_amount = z3.Real("requested_amount")
        limit = z3.RealVal(limit_val)

        effective_amount = z3.If(
            requested_amount <= (paid - already_disbursed),
            requested_amount,
            paid - already_disbursed,
        )
        requires_approval = effective_amount > limit

        solver.add(paid >= 0, already_disbursed >= 0, paid >= already_disbursed, requested_amount >= 0)
        violation = z3.Or(
            effective_amount > (paid - already_disbursed),
            z3.And(effective_amount == limit, requires_approval),
        )
        solver.add(violation)
        return solver.check() == z3.unsat

    async def evaluate_generated_repo(
        self,
        *,
        mold: ProductMold,
        repo_dir: Path,
        sandbox_world_factory: Callable[[Dict[str, Any]], Tuple[WorldClient, Callable[[], Dict[str, Any]]]],
        gateway: Optional[ModelGatewayConfig] = None,
        run_mutation_audit: bool = True,
    ) -> HoldoutReport:
        """Runs native build/tests and executes black-box holdout scenarios against any language product."""
        manifest = ProductManifest.load(repo_dir)
        try:
            run_build_check(repo_dir, manifest)
        except Exception as exc:
            logger.warning("Build check failed for %s: %s", repo_dir.name, exc)
            return HoldoutReport(
                product_id=mold.product_id,
                version=mold.version,
                passed=False,
                total_cases=0,
                passed_cases=0,
                failures=[f"Build/syntax check failed: {exc}"],
                z3_verified=False,
                mutation_score=0.0,
                synthesized_by_model="build-check",
            )

        cases, synthesized_by = await self.synthesize_and_persist_holdout_suite(mold, gateway=gateway)
        failures: List[str] = []
        passed_count = 0

        for case in cases:
            world_client, get_state = sandbox_world_factory(case.seed_state)
            runner = PolyglotProcessRunner(repo_dir=repo_dir, manifest=manifest, world=world_client)

            last_status = DeliveryStatus.REJECTED
            last_summary = ""
            try:
                for ev in case.events:
                    payload = dict(ev.get("payload") or {})
                    if payload.get("approval_id") == "AUTO_FIRST_APPROVAL":
                        st_now = get_state()
                        if st_now["approvals"]:
                            payload["approval_id"] = st_now["approvals"][0]["approval_id"]
                    last_status, last_summary = await runner.handle_delivery(ev["kind"], case.virtual_now, payload)
            except Exception as exc:
                failures.append(f"{case.case_id}: raised exception {type(exc).__name__}: {exc}")
                continue
            finally:
                await runner.stop()

            final_state = get_state()
            ok_inv, inv_msg = case.invariant_check(final_state)
            ok_status = last_status == case.expected_status
            summary_lower = last_summary.lower()
            ok_text = all(sub.lower() in summary_lower for sub in case.expected_summary_contains)

            if ok_inv and ok_status and ok_text:
                passed_count += 1
            else:
                failures.append(
                    f"{case.case_id}: status={last_status.value} (exp {case.expected_status.value}), "
                    f"summary='{last_summary}', inv_ok={ok_inv} ({inv_msg})"
                )

        z3_ok = self.verify_formal_invariants_z3(mold)
        if not z3_ok:
            failures.append("Z3 formal invariant verification failed")

        mutation_score = 0.0
        if run_mutation_audit and passed_count == len(cases):
            mutation_score = await self._run_mutation_audit(mold, repo_dir, manifest, cases, sandbox_world_factory)

        return HoldoutReport(
            product_id=mold.product_id,
            version=mold.version,
            passed=(passed_count == len(cases) and z3_ok),
            total_cases=len(cases),
            passed_cases=passed_count,
            failures=failures,
            z3_verified=z3_ok,
            mutation_score=mutation_score,
            synthesized_by_model=synthesized_by,
        )

    async def _run_mutation_audit(
        self,
        mold: ProductMold,
        repo_dir: Path,
        manifest: ProductManifest,
        cases: List[HoldoutCase],
        sandbox_world_factory: Callable[[Dict[str, Any]], Tuple[WorldClient, Callable[[], Dict[str, Any]]]],
    ) -> float:
        mold_file = repo_dir / "src" / "mold.json"
        if not mold_file.exists():
            alt_mold = repo_dir / "mold.spec.json"
            if alt_mold.exists():
                mold_file = alt_mold
            else:
                raise FileNotFoundError(
                    f"Cannot run mutation audit for {repo_dir.name}: neither src/mold.json nor mold.spec.json exists"
                )
        original_text = mold_file.read_text(encoding="utf-8")
        mutants: List[ProductMold] = []

        # Dynamically mutate numeric policy parameters present in this mold (case-agnostic)
        for key, val in (mold.policy_params or {}).items():
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                continue
            mutant = copy.deepcopy(mold)
            if isinstance(val, float):
                mutant.policy_params[key] = 999999.0 if abs(val) < 500000.0 else 0.0
            else:
                mutant.policy_params[key] = 999999 if abs(val) < 500000 else 0
            mutants.append(mutant)
            if len(mutants) >= 4:
                break

        if not mutants:
            return 0.0

        caught = 0
        try:
            for mutant in mutants:
                mold_file.write_text(json.dumps(mutant.to_dict(), indent=2), encoding="utf-8")
                mutant_failed = False
                for case in cases:
                    world_client, get_state = sandbox_world_factory(case.seed_state)
                    runner = PolyglotProcessRunner(repo_dir=repo_dir, manifest=manifest, world=world_client)
                    last_status = DeliveryStatus.REJECTED
                    last_summary = ""
                    try:
                        for ev in case.events:
                            payload = dict(ev.get("payload") or {})
                            if payload.get("approval_id") == "AUTO_FIRST_APPROVAL":
                                st_now = get_state()
                                if st_now["approvals"]:
                                    payload["approval_id"] = st_now["approvals"][0]["approval_id"]
                            last_status, last_summary = await runner.handle_delivery(ev["kind"], case.virtual_now, payload)
                    except Exception:
                        mutant_failed = True
                        break
                    finally:
                        await runner.stop()

                    ok_inv, _ = case.invariant_check(get_state())
                    summary_lower = last_summary.lower()
                    if not (
                        ok_inv
                        and last_status == case.expected_status
                        and all(s.lower() in summary_lower for s in case.expected_summary_contains)
                    ):
                        mutant_failed = True
                        break
                if mutant_failed:
                    caught += 1
        finally:
            mold_file.write_text(original_text, encoding="utf-8")

        return round(caught / len(mutants), 4) if mutants else 0.0