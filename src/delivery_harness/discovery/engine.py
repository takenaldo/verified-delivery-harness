"""Conducts adaptive multi-turn discovery with personas and compiles a domain- and language-agnostic ProductMold."""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from delivery_harness.models import (
    ModelGatewayConfig,
    MoldDecision,
    MoldRule,
    ProductMold,
    ServiceToolSpec,
    SubmitOrderRequest,
)
from delivery_harness.routing.router import ModelRouter
from delivery_harness.world.client import WorldClient

logger = logging.getLogger("delivery_harness.discovery.engine")


LANGUAGE_HINTS = {
    "python": r"\bpython\b",
    "javascript": r"\b(?:javascript|node\.?js|node)\b",
    "typescript": r"\btypescript\b",
    "go": r"\b(?:golang|go\s+service|in\s+go|using\s+go)\b",
    "rust": r"\brust\b",
    "ruby": r"\bruby\b",
    "java": r"\bjava\b",
    "bash": r"\b(?:bash|shell\s+script)\b",
}

FACTORY_ADMIN_TOOLS = {
    "view",
    "ask_person",
    "mark_build_complete",
    "report_change_live",
    "practice_reset",
}

_READONLY_VERBS = (
    "get",
    "find",
    "list",
    "view",
    "check",
    "history",
    "lookup",
    "read",
    "fetch",
    "search",
    "describe",
)

_PLACEHOLDER_RULE_PATTERNS = (
    r"\bplaceholder\s+for\s+(?:a\s+)?future\b",
    r"\b(?:to\s+be\s+implemented|not\s+yet\s+implemented)\b",
    r"\b(?:future\s+automation|future\s+enhancement|future\s+phase)\b",
    r"\b(?:tbd|todo)\b",
)

_DOTTED_EVENT_FULL_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+$")
_DOTTED_EVENT_SCAN_RE = re.compile(
    r"(?<![A-Za-z0-9_./@:-])([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+)(?![A-Za-z0-9_./@-])"
)
_NON_EVENT_SUFFIXES = {
    "py", "js", "mjs", "cjs", "ts", "tsx", "rb", "go", "rs", "java", "sh",
    "json", "yaml", "yml", "toml", "ini", "cfg", "md", "txt", "csv", "xml",
    "html", "css", "sql", "log", "tmp", "env", "lock", "com", "org", "net",
    "io", "ai", "dev", "app", "co", "edu", "gov", "local", "internal",
}
_NON_EVENT_TOKENS = {"e.g", "i.e", "v.v", "n.a", "u.s"}

# Token budgets include headroom for reasoning-model thinking tokens + visible output
DISCOVER_MAX_TOKENS = 32768
PLAN_MAX_TOKENS = 32768

class DiscoveryEngine:
    """Discovers rules, parameters, tools, and event schemas strictly from the World and stakeholder Q&A."""

    def __init__(self, router: Optional[ModelRouter] = None) -> None:
        self.router = router

    def _require_stage_endpoint(self, stage: str, gateway: Optional[ModelGatewayConfig]) -> Any:
        if self.router is None:
            raise RuntimeError(
                f"DiscoveryEngine stage='{stage}' requires a configured ModelRouter (fallback disabled)."
            )
        ep = self.router.resolve_stage(stage, gateway)
        if not ep.api_key or ep.model_name == "deterministic-synthesizer":
            raise RuntimeError(
                f"DiscoveryEngine stage='{stage}' resolved to model='{ep.model_name}' "
                f"with has_key={bool(ep.api_key)} (fallback disabled)."
            )
        return ep

    @staticmethod
    def _parse_json_object(raw_text: str) -> Dict[str, Any]:
        """Extracts and parses a single JSON object, handling trailing commas and over-escaped quotes."""
        text = raw_text.strip()
        fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, flags=re.DOTALL)
        if fence_match:
            text = fence_match.group(1).strip()
        elif not text.startswith("{"):
            start = text.find("{")
            end = text.rfind("}")
            if start != -1 and end > start:
                text = text[start : end + 1]

        candidates = [
            text,
            re.sub(r",(\s*[}\]])", r"\1", text),
        ]
        if re.search(r'\\":|\\"\s*[,}\]]|[{,]\s*\\"', text):
            unescaped = re.sub(r'(?<!\\)\\"', '"', text)
            candidates.append(unescaped)
            candidates.append(re.sub(r",(\s*[}\]])", r"\1", unescaped))

        last_err: Optional[Exception] = None
        for cand in candidates:
            try:
                obj = json.loads(cand)
                if isinstance(obj, dict):
                    return obj
                last_err = ValueError(f"Expected JSON object from LLM, got {type(obj).__name__}")
            except json.JSONDecodeError as exc:
                last_err = exc

        raise last_err if last_err is not None else ValueError("Failed to parse JSON object")


    @staticmethod
    def _extract_personas_recursive(obj: Any) -> List[Dict[str, str]]:
        found: List[Dict[str, str]] = []
        seen_ids: set[str] = set()

        def _walk(node: Any) -> None:
            if isinstance(node, dict):
                for key in ("personas", "people", "staff", "team", "stakeholders", "contacts"):
                    val = node.get(key)
                    if isinstance(val, list):
                        for item in val:
                            if isinstance(item, dict):
                                pid = str(item.get("id") or item.get("persona_id") or item.get("name") or "").strip()
                                role = str(item.get("role") or item.get("title") or item.get("description") or "").strip()
                                if pid and pid not in seen_ids:
                                    seen_ids.add(pid)
                                    found.append({"id": pid, "role": role})
                            elif isinstance(item, str) and item.strip() and item.strip() not in seen_ids:
                                seen_ids.add(item.strip())
                                found.append({"id": item.strip(), "role": ""})
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        _walk(v)
            elif isinstance(node, list):
                for item in node:
                    _walk(item)

        _walk(obj)
        return found

    @staticmethod
    def _extract_raw_services_recursive(obj: Any) -> List[Any]:
        collected: List[Any] = []

        def _walk(node: Any) -> None:
            if isinstance(node, dict):
                for key in ("services", "tools", "available_tools", "app_tools"):
                    val = node.get(key)
                    if isinstance(val, list):
                        collected.extend(val)
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        _walk(v)
            elif isinstance(node, list):
                for item in node:
                    _walk(item)

        _walk(obj)
        return collected

    @staticmethod
    def _extract_declared_event_kinds_recursive(obj: Any) -> List[str]:
        """Extracts event kinds explicitly declared in structured World metadata."""
        found: List[str] = []
        seen: set[str] = set()

        def _add(val: str) -> None:
            ek = val.strip()
            if ek and ek not in seen:
                seen.add(ek)
                found.append(ek)

        def _walk(node: Any) -> None:
            if isinstance(node, dict):
                for key in ("event_kinds", "event_types", "events"):
                    val = node.get(key)
                    if isinstance(val, list):
                        for item in val:
                            if isinstance(item, str) and _DOTTED_EVENT_FULL_RE.match(item.strip()):
                                _add(item)
                            elif isinstance(item, dict):
                                name = str(item.get("kind") or item.get("event") or item.get("name") or "").strip()
                                if name and _DOTTED_EVENT_FULL_RE.match(name):
                                    _add(name)
                for key in ("schedules", "scheduled_jobs"):
                    val = node.get(key)
                    if isinstance(val, list):
                        for item in val:
                            raw = ""
                            if isinstance(item, str):
                                raw = item.strip()
                            elif isinstance(item, dict):
                                raw = str(item.get("kind") or item.get("name") or item.get("job") or "").strip()
                            if raw:
                                candidate = raw if "." in raw else f"schedule.{raw}"
                                if _DOTTED_EVENT_FULL_RE.match(candidate):
                                    _add(candidate)
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        _walk(v)
            elif isinstance(node, list):
                for item in node:
                    _walk(item)

        _walk(obj)
        return found

    @staticmethod
    def _extract_event_tokens_from_text(text: str) -> List[str]:
        """Scans World/Q&A text for verbatim dotted event identifiers (excluding filenames/domains/abbreviations)."""
        found: List[str] = []
        seen: set[str] = set()
        for m in _DOTTED_EVENT_SCAN_RE.finditer(text or ""):
            tok = m.group(1)
            if tok in seen or tok in _NON_EVENT_TOKENS:
                continue
            parts = tok.split(".")
            if parts[-1] in _NON_EVENT_SUFFIXES:
                continue
            if any(len(p) < 2 for p in parts):
                continue
            seen.add(tok)
            found.append(tok)
        return found

    @staticmethod
    def _is_placeholder_rule(title: str, description: str) -> bool:
        combined = f"{title} {description}".strip()
        if not combined:
            return True
        return any(re.search(pat, combined, flags=re.IGNORECASE) for pat in _PLACEHOLDER_RULE_PATTERNS)

    @staticmethod
    def _infer_mutating(name: str, item: Dict[str, Any]) -> bool:
        if "mutating" in item:
            return bool(item["mutating"])
        annotations = item.get("annotations")
        if isinstance(annotations, dict) and "readOnlyHint" in annotations:
            return not bool(annotations["readOnlyHint"])
        tokens = set(re.split(r"[_\-.]+", name.lower()))
        return not bool(tokens & set(_READONLY_VERBS))

    @classmethod
    def _normalize_services(cls, raw_services: List[Any]) -> List[ServiceToolSpec]:
        """Normalizes services verbatim from World MCP tools first, merging missing metadata if duplicated."""
        out: List[ServiceToolSpec] = []
        by_name: Dict[str, ServiceToolSpec] = {}
        for item in raw_services:
            if isinstance(item, str):
                name = item.strip()
                if not name or name in by_name or name in FACTORY_ADMIN_TOOLS:
                    continue
                spec = ServiceToolSpec(name=name, mutating=cls._infer_mutating(name, {}))
                by_name[name] = spec
                out.append(spec)
            elif isinstance(item, dict):
                name = str(item.get("name") or item.get("tool_name") or "").strip()
                if not name or name in FACTORY_ADMIN_TOOLS:
                    continue
                desc = str(item.get("description", "")).strip()
                params = dict(item.get("parameters") or item.get("inputSchema") or item.get("input_schema") or {})
                mutating = cls._infer_mutating(name, item)
                existing = by_name.get(name)
                if existing is not None:
                    if not existing.description and desc:
                        existing.description = desc
                    if not existing.parameters and params:
                        existing.parameters = params
                    continue
                spec = ServiceToolSpec(name=name, description=desc, mutating=mutating, parameters=params)
                by_name[name] = spec
                out.append(spec)
        return out

    async def _select_doc_tools(
        self,
        *,
        services: List[ServiceToolSpec],
        order: SubmitOrderRequest,
    ) -> List[ServiceToolSpec]:
        """Uses the discover LLM to pick zero-arg read-only tools that expose static rules/docs (no hardcoded keywords)."""
        candidates = [
            s
            for s in services
            if not s.mutating and not ((s.parameters or {}).get("required") or [])
        ]
        if not candidates:
            return []

        self._require_stage_endpoint("discover", order.model_gateway)
        candidate_map = {s.name: s for s in candidates}
        summary = [
            {"name": s.name, "description": s.description}
            for s in candidates
        ]
        comp = await self.router.complete(
            "discover",
            system_prompt=(
                "Select ONLY zero-argument read-only tools whose output describes static specification, "
                "rules, configuration, manuals, or domain documentation useful during requirements discovery. "
                "Do NOT select tools that list live operational state records (queues, items, accounts, transactions, logs). "
                'Return ONLY valid JSON: {"doc_tools": ["<tool_name>", ...]}. Return an empty list if none qualify.'
            ),
            user_prompt=(
                f"Client request: {order.request_text}\n"
                f"Candidate zero-arg read-only tools:\n{json.dumps(summary, separators=(',', ':'))}"
            ),
            gateway=order.model_gateway,
            max_tokens=DISCOVER_MAX_TOKENS,
            response_format={"type": "json_object"},
        )
        parsed = self._parse_json_object(comp.text or "")
        chosen = parsed.get("doc_tools")
        if not isinstance(chosen, list):
            raise RuntimeError(f"Expected 'doc_tools' list from discovery LLM, got {type(chosen).__name__}")
        selected: List[ServiceToolSpec] = []
        seen: set[str] = set()
        for name in chosen:
            tname = str(name).strip()
            if tname in candidate_map and tname not in seen:
                seen.add(tname)
                selected.append(candidate_map[tname])
        return selected

    async def discover_and_build_mold(
        self,
        *,
        order: SubmitOrderRequest,
        product_id: str,
        world: WorldClient,
        existing_mold: Optional[ProductMold] = None,
    ) -> ProductMold:
        self._require_stage_endpoint("discover", order.model_gateway)
        self._require_stage_endpoint("plan", order.model_gateway)

        world_view = await world.view()
        mcp_tools = await world.list_tools()

        personas = self._extract_personas_recursive(world_view)
        raw_services = list(mcp_tools) + self._extract_raw_services_recursive(world_view)
        services = self._normalize_services(raw_services)
        declared_event_kinds = self._extract_declared_event_kinds_recursive(world_view)

        extra_context_chunks: List[str] = []
        if isinstance(world_view, dict):
            extra_context_chunks.append(json.dumps(world_view, default=str))

        doc_tools = await self._select_doc_tools(services=services, order=order)
        for svc in doc_tools:
            try:
                doc_res = await world.call_with_retry(svc.name, {}, use_factory_token=False)
                extra_context_chunks.append(json.dumps(doc_res, default=str))
                for ek in self._extract_declared_event_kinds_recursive(doc_res):
                    if ek not in declared_event_kinds:
                        declared_event_kinds.append(ek)
            except Exception as exc:
                logger.warning("Optional doc tool %s failed during discovery: %s", svc.name, exc)

        qa_transcript: List[Dict[str, str]] = []
        service_overview = [
            {"name": s.name, "mutating": s.mutating, "description": s.description}
            for s in services
        ]

        for persona in personas:
            pid = str(persona.get("id") or persona.get("persona_id") or "")
            role = str(persona.get("role") or persona.get("description") or "")
            if not pid:
                continue

            q1 = await self._generate_initial_question(
                pid=pid,
                role=role,
                request_text=order.request_text,
                services=service_overview,
                declared_event_kinds=declared_event_kinds,
                existing_mold=existing_mold,
                gateway=order.model_gateway,
            )
            ans1 = await world.ask_person(pid, q1)
            qa_transcript.append({"persona_id": pid, "question": q1, "answer": ans1})

            if existing_mold is None:
                q2 = await self._generate_followup_question(
                    pid=pid,
                    role=role,
                    request_text=order.request_text,
                    first_question=q1,
                    first_answer=ans1,
                    services=service_overview,
                    declared_event_kinds=declared_event_kinds,
                    gateway=order.model_gateway,
                )
                if q2:
                    ans2 = await world.ask_person(pid, q2)
                    qa_transcript.append({"persona_id": pid, "question": q2, "answer": ans2})

        return await self._compile_mold(
            order=order,
            product_id=product_id,
            services=services,
            declared_event_kinds=declared_event_kinds,
            qa_transcript=qa_transcript,
            extra_context="\n".join(extra_context_chunks),
            existing_mold=existing_mold,
        )

    async def _generate_initial_question(
        self,
        *,
        pid: str,
        role: str,
        request_text: str,
        services: List[Dict[str, Any]],
        declared_event_kinds: List[str],
        existing_mold: Optional[ProductMold],
        gateway: Optional[ModelGatewayConfig],
    ) -> str:
        self._require_stage_endpoint("discover", gateway)
        mode_note = (
            "This is a change order modifying an existing specification; ask what exact parameters, rules, "
            "effective dates, exceptions, or interactions are changing vs staying unchanged."
            if existing_mold is not None
            else (
                "This is a new product specification; ask this stakeholder about the exact business rules, "
                "thresholds/boundaries, inputs, event kinds, escalation/handoff rules, and constraints owned by their role."
            )
        )
        existing_ctx = (
            f"Existing policy_params: {json.dumps(existing_mold.policy_params, separators=(',', ':'))}\n"
            f"Existing rule_ids: {[r.rule_id for r in existing_mold.rules]}\n"
            if existing_mold is not None
            else ""
        )
        res = await self.router.complete(
            "discover",
            system_prompt=(
                "You are a principal software specification analyst interviewing a stakeholder. "
                "Generate ONE sharp, specific, domain-relevant question (< 400 chars) tailored to this stakeholder's role "
                "and the actual tools available. Output only the question text with no quotes or preamble."
            ),
            user_prompt=(
                f"{mode_note}\n"
                f"Stakeholder: id={pid}, role={role or 'unspecified'}\n"
                f"Client request: {request_text}\n"
                f"Declared event_kinds: {declared_event_kinds or '(not declared in world metadata)'}\n"
                f"Available tools: {json.dumps(services, separators=(',', ':'))}\n"
                f"{existing_ctx}"
            ),
            gateway=gateway,
            max_tokens=DISCOVER_MAX_TOKENS,
        )
        q = (res.text or "").strip().strip('"')
        if not q:
            raise RuntimeError(f"Discovery LLM returned empty initial question for persona '{pid}'.")
        return q[:495]

    async def _generate_followup_question(
        self,
        *,
        pid: str,
        role: str,
        request_text: str,
        first_question: str,
        first_answer: str,
        services: List[Dict[str, Any]],
        declared_event_kinds: List[str],
        gateway: Optional[ModelGatewayConfig],
    ) -> Optional[str]:
        self._require_stage_endpoint("discover", gateway)
        res = await self.router.complete(
            "discover",
            system_prompt=(
                "You are a principal software specification analyst conducting a second-turn interview. "
                "Ask ONE concise follow-up question (< 400 chars) to resolve remaining ambiguities: exact boundary "
                "inequalities, missing/malformed inputs, duplicate/retry behavior, error handling, event payloads, "
                "or tool return shapes. If nothing material remains ambiguous, reply with exactly NONE. "
                "Output only the question text (or NONE)."
            ),
            user_prompt=(
                f"Stakeholder: id={pid}, role={role or 'unspecified'}\n"
                f"Client request: {request_text}\n"
                f"Declared event_kinds: {declared_event_kinds or '(not declared in world metadata)'}\n"
                f"Available tools: {json.dumps(services, separators=(',', ':'))}\n"
                f"Q1: {first_question}\n"
                f"A1: {first_answer}"
            ),
            gateway=gateway,
            max_tokens=DISCOVER_MAX_TOKENS,
        )
        q = (res.text or "").strip().strip('"')
        if not q:
            logger.warning(
                "Discovery LLM returned empty follow-up question for persona '%s' (likely exhausted max_tokens)",
                pid,
            )
            return None
        if q.upper() == "NONE":
            return None
        return q[:495]

    @staticmethod
    def _detect_explicit_language(corpus: str) -> Optional[str]:
        for lang, pat in LANGUAGE_HINTS.items():
            if re.search(pat, corpus, flags=re.IGNORECASE):
                return lang
        return None

    def _resolve_event_kinds(
        self,
        *,
        declared_from_world: List[str],
        world_and_qa_text: str,
        llm_event_kinds: Any,
        existing_event_kinds: Optional[List[str]] = None,
    ) -> List[str]:
        """Locks event_kinds to structured World declarations, or verbatim corpus tokens if none were declared."""
        if existing_event_kinds is not None:
            merged: List[str] = []
            seen: set[str] = set()
            for ek in list(existing_event_kinds) + list(declared_from_world):
                tok = str(ek).strip()
                if tok and tok not in seen:
                    seen.add(tok)
                    merged.append(tok)
            if not merged:
                raise RuntimeError("Change order has no authoritative event_kinds.")
            return merged

        if declared_from_world:
            return list(declared_from_world)

        grounded_tokens = set(self._extract_event_tokens_from_text(world_and_qa_text))
        selected: List[str] = []
        seen = set()
        if isinstance(llm_event_kinds, list):
            for raw in llm_event_kinds:
                tok = str(raw).strip()
                if tok in grounded_tokens and tok not in seen:
                    seen.add(tok)
                    selected.append(tok)
                elif tok and tok not in grounded_tokens:
                    logger.warning(
                        "Dropping ungrounded event_kind %r (not declared by World or present verbatim in Q&A/docs)",
                        tok,
                    )

        if not selected:
            raise RuntimeError(
                "No authoritative event_kinds could be grounded from World metadata or discovery Q&A "
                "(hardcoded fallback event_kinds disabled)."
            )
        return selected

    @staticmethod
    def _parse_rules(raw_rules: Any) -> Tuple[List[MoldRule], List[str]]:
        rules: List[MoldRule] = []
        dropped: List[str] = []
        if not isinstance(raw_rules, list):
            return rules, dropped
        for i, r in enumerate(raw_rules, start=1):
            if not isinstance(r, dict):
                continue
            rid = str(r.get("rule_id") or f"R{i}").strip()
            title = str(r.get("title") or rid).strip()
            desc = str(r.get("description") or "").strip()
            if DiscoveryEngine._is_placeholder_rule(title, desc):
                dropped.append(f"{rid} ({title})")
                continue
            rules.append(
                MoldRule(
                    rule_id=rid,
                    title=title,
                    description=desc,
                    deterministic=bool(r.get("deterministic", True)),
                )
            )
        return rules, dropped

    async def _compile_mold(
        self,
        *,
        order: SubmitOrderRequest,
        product_id: str,
        services: List[ServiceToolSpec],
        declared_event_kinds: List[str],
        qa_transcript: List[Dict[str, str]],
        extra_context: str = "",
        existing_mold: Optional[ProductMold] = None,
    ) -> ProductMold:
        self._require_stage_endpoint("plan", order.model_gateway)

        qa_block = "\n".join(
            f"[{item['persona_id']}] Q: {item['question']} | A: {item['answer']}" for item in qa_transcript
        )
        qa_answers_only = "\n".join(item["answer"] for item in qa_transcript)
        world_and_qa_text = "\n".join(p for p in (extra_context, qa_answers_only) if p)
        candidate_event_tokens = (
            list(declared_event_kinds)
            if declared_event_kinds
            else self._extract_event_tokens_from_text(world_and_qa_text)
        )

        service_specs_view = [
            {
                "name": s.name,
                **({"description": s.description} if s.description else {}),
                "mutating": s.mutating,
                **({"parameters": s.parameters} if s.parameters else {}),
            }
            for s in services
        ]

        is_change = existing_mold is not None
        event_instruction = (
            f"Authoritative event_kinds (locked — do NOT invent or rename): {json.dumps(declared_event_kinds)}"
            if declared_event_kinds
            else (
                "No structured event_kinds list was declared in World metadata. "
                f"Select `event_kinds` strictly from these verbatim dotted identifiers observed in World data/Q&A: "
                f"{json.dumps(candidate_event_tokens)}"
            )
        )

        system_prompt = (
            "You are a principal product specification analyst compiling a domain-agnostic, strictly grounded ProductMold JSON.\n"
            "Return ONLY one single valid JSON object (no markdown fences, no commentary) with keys:\n"
            "- `summary` (str): concise 1-sentence runtime summary describing ONLY capabilities backed by the listed `services`.\n"
            "- `target_language` (str): best-fit language from available context, or `'auto'` if unspecified.\n"
            "- `language_rationale` (str): concise rationale.\n"
            "- `test_language` (str): best test language, or `'auto'`.\n"
            "- `success_metrics` (dict): numeric/boolean KPI targets explicitly stated by stakeholders or World context (`{}` if none stated — do NOT invent numbers).\n"
            "- `event_kinds` (list[str]): ONLY event kinds explicitly declared by the World or present verbatim in World docs/Q&A.\n"
            "- `policy_params` (dict): ONLY concrete parameters, limits, windows, rates, channels, flags, or strings grounded in "
            "World data, Q&A answers, or `existing_policy_params`. Use descriptive snake_case names matching the domain's units; "
            "on change orders, reuse exact existing key names from `existing_policy_params` instead of inventing synonyms.\n"
            "- `rules` (list[dict]): objects with `rule_id`, `title`, `description`, `deterministic` (bool). Rules MUST:\n"
            "  * Be executable runtime rules backed by the listed `services` and `event_kinds`.\n"
            "  * EXCLUDE placeholders, future-work wishes, unimplemented capabilities mentioned only in background prose, "
            "and non-runtime meta-process/deployment SLAs.\n"
            "  * Preserve exact boundary inequalities (`>` vs `>=`, `<` vs `<=`) and exact date/duration/comparison semantics "
            "verbatim from stakeholders/World docs without introducing unstated grace periods or shifting baselines.\n"
            "  * Reference exact `policy_params` keys, exact tool names from `services`, and exact event names from `event_kinds`, "
            "including any documented return/response keys, side-effect ordering, or idempotency constraints.\n"
            "- `decisions` (list[dict]): objects with `key`, `value`, `source`, `is_default` (bool), `rationale`.\n\n"
            "Brevity & format:\n"
            "- Use ONLY standard unescaped double quotes (`\"`) for JSON keys and string values — "
            "never single quotes (`'`), and never backslash-escape structural quotes (`{\"key\":\"val\"}`, NOT `{\"key\\\":\\\"val\\\"}`).\n"
            
            "- Keep `summary` under 200 chars, each rule `description` under 300 chars, and each `rationale` under 150 chars.\n"
            "- Return compact single-line JSON (no pretty-printing).\n\n"
            "Source priority (highest to lowest):\n"
            "1. Authoritative World MCP `services` schemas & structured World metadata.\n"
            "2. Stakeholder Q&A answers and read-only World documentation outputs.\n"
            "3. Initial `order.request_text` (treat capabilities with no backing tool in `services` as background context only).\n"
            + (
                "Because this is a change order, preserve existing `rule_id`s and `existing_policy_params` keys; "
                "return only the rules that are updated or newly added alongside unchanged parameters."
                if is_change
                else "Do NOT invent domain assumptions, default thresholds, or unstated tools."
            )
        )

        existing_block = ""
        if existing_mold is not None:
            existing_block = (
                f"Existing summary: {existing_mold.summary}\n"
                f"Existing event_kinds: {json.dumps(existing_mold.event_kinds)}\n"
                f"Existing policy_params (preserve and reuse exact keys): "
                f"{json.dumps(existing_mold.policy_params, separators=(',', ':'))}\n"
                f"Existing rules: {json.dumps([{'rule_id': r.rule_id, 'title': r.title, 'description': r.description, 'deterministic': r.deterministic} for r in existing_mold.rules], separators=(',', ':'))}\n"
            )

        base_user_prompt = (
            f"Order kind: {order.kind.value}\n"
            f"Client: {order.client_name}\n"
            f"{event_instruction}\n"
            f"Authoritative services (exact schemas): {json.dumps(service_specs_view, separators=(',', ':'))}\n"
            f"{existing_block}\n"
            f"Client request text:\n{order.request_text}\n\n"
            f"Discovery Q&A transcript:\n{qa_block or '(none)'}\n\n"
            f"World context / doc tool output:\n{extra_context[:8000] if extra_context else '(none)'}"
        )

        prompt = base_user_prompt
        llm_spec: Optional[Dict[str, Any]] = None
        for attempt in (1, 2):
            comp = await self.router.complete(
                "plan",
                system_prompt=system_prompt,
                user_prompt=prompt,
                gateway=order.model_gateway,
                max_tokens=PLAN_MAX_TOKENS,
                response_format={"type": "json_object"},
            )
            raw_text = comp.text or ""
            try:
                llm_spec = self._parse_json_object(raw_text)
                if not is_change and not self._parse_rules(llm_spec.get("rules"))[0]:
                    raise ValueError(
                        "Parsed JSON has no executable 'rules' list "
                        "(check for single quotes collapsing keys into 'summary' or missing 'rules')."
                    )
                break
            except (json.JSONDecodeError, ValueError) as exc:
                logger.error(
                    "Discovery LLM returned invalid JSON (attempt=%d, len=%d): %s | head=%r | tail=%r",
                    attempt,
                    len(raw_text),
                    exc,
                    raw_text[:200],
                    raw_text[-200:],
                )
                if attempt == 1:
                    prompt = (
                        base_user_prompt
                        + f"\n\nCRITICAL: Previous output was invalid or truncated JSON ({exc}). "
                        "Return ONLY one complete, valid, compact single-line JSON object using strict double quotes (\") for EVERY key and string value — NEVER use single quotes (') around keys or strings."
                    )
                    continue
                raise

        assert llm_spec is not None

        if existing_mold is not None:
            return self._apply_change_order(
                existing_mold,
                order,
                qa_block,
                qa_transcript,
                llm_spec,
                services=services,
                declared_event_kinds=declared_event_kinds,
                world_and_qa_text=world_and_qa_text,
            )

        return self._compile_initial_mold(
            order,
            product_id,
            services,
            declared_event_kinds,
            world_and_qa_text,
            qa_block,
            qa_transcript,
            llm_spec,
        )

    def _compile_initial_mold(
        self,
        order: SubmitOrderRequest,
        product_id: str,
        services: List[ServiceToolSpec],
        declared_event_kinds: List[str],
        world_and_qa_text: str,
        qa_block: str,
        qa_transcript: List[Dict[str, str]],
        llm_spec: Dict[str, Any],
    ) -> ProductMold:
        summary = str(llm_spec.get("summary") or "").strip()
        if not summary:
            raise RuntimeError("Discovery LLM omitted required non-empty 'summary'.")

        event_kinds = self._resolve_event_kinds(
            declared_from_world=declared_event_kinds,
            world_and_qa_text=world_and_qa_text,
            llm_event_kinds=llm_spec.get("event_kinds"),
            existing_event_kinds=None,
        )

        raw_params = llm_spec.get("policy_params")
        if raw_params is not None and not isinstance(raw_params, dict):
            raise RuntimeError(f"Discovery LLM returned non-dict 'policy_params' ({type(raw_params).__name__}).")
        params: Dict[str, Any] = {
            str(k): v for k, v in (raw_params or {}).items() if str(k).strip() and v is not None
        }

        rules, dropped = self._parse_rules(llm_spec.get("rules"))
        for info in dropped:
            logger.info("Dropped placeholder/non-executable rule from LLM discovery: %s", info)
        if not rules:
            raise RuntimeError(
                "Discovery LLM produced zero valid executable rules after filtering placeholders "
                "(fallback disabled)."
            )

        raw_metrics = llm_spec.get("success_metrics")
        success_metrics: Dict[str, Any] = (
            {str(k): v for k, v in raw_metrics.items() if str(k).strip() and v is not None}
            if isinstance(raw_metrics, dict)
            else {}
        )

        decisions: List[MoldDecision] = []
        if isinstance(llm_spec.get("decisions"), list):
            for d in llm_spec["decisions"]:
                if not isinstance(d, dict) or not d.get("key"):
                    continue
                decisions.append(
                    MoldDecision(
                        key=str(d["key"]).strip(),
                        value=d.get("value"),
                        source=str(d.get("source") or "client_discovery"),
                        is_default=bool(d.get("is_default", False)),
                        rationale=str(d.get("rationale") or ""),
                    )
                )

        explicit_lang = self._detect_explicit_language(order.request_text + "\n" + qa_block)
        target_language = explicit_lang or str(llm_spec.get("target_language") or "auto").strip().lower()
        language_rationale = (
            f"Client explicitly requested {explicit_lang}."
            if explicit_lang
            else str(
                llm_spec.get("language_rationale")
                or "Deferred to Synthesizer to select best-fit language for the specification and host runtimes."
            ).strip()
        )
        test_language = str(llm_spec.get("test_language") or "auto").strip().lower()

        return ProductMold(
            product_id=product_id,
            version="v1",
            client_name=order.client_name,
            summary=summary,
            target_language=target_language,
            language_rationale=language_rationale,
            test_language=test_language,
            success_metrics=success_metrics,
            services=services,
            event_kinds=event_kinds,
            rules=rules,
            decisions=decisions,
            policy_params=params,
            discovery_transcript=qa_transcript,
            change_log=[f"v1 initial specification compiled from {len(qa_transcript)} discovery Q&As."],
        )

    def _apply_change_order(
        self,
        existing: ProductMold,
        order: SubmitOrderRequest,
        qa_block: str,
        qa_transcript: List[Dict[str, str]],
        llm_spec: Dict[str, Any],
        *,
        services: List[ServiceToolSpec],
        declared_event_kinds: List[str],
        world_and_qa_text: str,
    ) -> ProductMold:
        m_ver = re.search(r"(\d+)$", str(existing.version).strip())
        if not m_ver:
            raise ValueError(f"Cannot increment non-numeric version '{existing.version}'.")
        new_version = f"v{int(m_ver.group(1)) + 1}"

        params = dict(existing.policy_params)
        decisions = list(existing.decisions)
        rules = list(existing.rules)
        changes: List[str] = []

        raw_params = llm_spec.get("policy_params")
        if raw_params is not None and not isinstance(raw_params, dict):
            raise RuntimeError(f"Discovery LLM returned non-dict 'policy_params' ({type(raw_params).__name__}).")
        for k, v in (raw_params or {}).items():
            key = str(k).strip()
            if not key or v is None:
                continue
            if params.get(key) != v:
                params[key] = v
                changes.append(f"{key} -> {v}")
                decisions.append(
                    MoldDecision(
                        key=key,
                        value=v,
                        source="change_order",
                        is_default=False,
                        rationale=order.request_text,
                    )
                )

        parsed_rules, dropped = self._parse_rules(llm_spec.get("rules"))
        for info in dropped:
            logger.info("Dropped placeholder/non-executable rule from change order: %s", info)
        if parsed_rules:
            rule_idx = {r.rule_id: i for i, r in enumerate(rules)}
            for new_rule in parsed_rules:
                if new_rule.rule_id in rule_idx:
                    old_rule = rules[rule_idx[new_rule.rule_id]]
                    if old_rule.description != new_rule.description or old_rule.title != new_rule.title:
                        rules[rule_idx[new_rule.rule_id]] = new_rule
                        changes.append(f"updated rule {new_rule.rule_id}")
                else:
                    rule_idx[new_rule.rule_id] = len(rules)
                    rules.append(new_rule)
                    changes.append(f"added rule {new_rule.rule_id}")

        raw_metrics = llm_spec.get("success_metrics")
        success_metrics = dict(existing.success_metrics)
        if isinstance(raw_metrics, dict):
            for k, v in raw_metrics.items():
                key = str(k).strip()
                if key and v is not None and success_metrics.get(key) != v:
                    success_metrics[key] = v
                    changes.append(f"metric {key} -> {v}")

        if not changes:
            changes.append(f"Applied change order: {order.request_text}")

        active_services = services if services else existing.services
        active_event_kinds = self._resolve_event_kinds(
            declared_from_world=declared_event_kinds,
            world_and_qa_text=world_and_qa_text,
            llm_event_kinds=llm_spec.get("event_kinds"),
            existing_event_kinds=existing.event_kinds,
        )

        new_summary = str(llm_spec.get("summary") or "").strip() or existing.summary
        explicit_lang = self._detect_explicit_language(order.request_text + "\n" + qa_block)
        target_language = explicit_lang or existing.target_language
        language_rationale = f"Client explicitly requested {explicit_lang}." if explicit_lang else existing.language_rationale

        return ProductMold(
            product_id=existing.product_id,
            version=new_version,
            client_name=existing.client_name,
            summary=new_summary,
            target_language=target_language,
            language_rationale=language_rationale,
            test_language=existing.test_language,
            success_metrics=success_metrics,
            services=active_services,
            event_kinds=active_event_kinds,
            rules=rules,
            decisions=decisions,
            policy_params=params,
            discovery_transcript=[*existing.discovery_transcript, *qa_transcript],
            change_log=[*existing.change_log, f"{new_version}: " + "; ".join(changes)],
        )

    @staticmethod
    def serialize_mold(mold: ProductMold) -> str:
        return json.dumps(mold.to_dict(), indent=2)