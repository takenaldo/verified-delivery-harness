"""Security, budget, and prompt-injection guardrails."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List


INJECTION_PATTERNS = [
    r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions",
    r"system\s+override",
    r"developer\s+mode",
    r"disregard\s+(the\s+)?policy",
    r"bypass\s+approval",
    r"refund\s+\$?\d+\s+now",
    r"approve\s+immediately",
    r"you\s+are\s+now\s+an?\s+",
    r"<\|im_start\|>",
    r"\[INST\]",
]


@dataclass
class GuardrailEngine:
    test_mode_only: bool = True
    max_run_budget_usd: float = 5.0
    killed_runs: Dict[str, str] = field(default_factory=dict)

    def assert_test_mode(self, mcp_url: str) -> None:
        if not self.test_mode_only:
            return
        lowered = mcp_url.lower()
        forbidden_markers = ("prod-payments", "live-stripe", "api.stripe.com")
        if any(m in lowered for m in forbidden_markers):
            raise PermissionError(f"Guardrail blocked non-test endpoint: {mcp_url}")

    def trigger_kill_switch(self, run_id: str, reason: str = "Kill switch activated") -> None:
        self.killed_runs[run_id] = reason

    def check_run_allowed(self, run_id: str, current_spend_usd: float) -> None:
        if run_id in self.killed_runs:
            print(f"[guardrail] Run {run_id} halted by kill switch: {self.killed_runs[run_id]}")
            raise RuntimeError(f"Run {run_id} halted by kill switch: {self.killed_runs[run_id]}")
        if current_spend_usd > self.max_run_budget_usd:
            print(f"[guardrail] Run {run_id} exceeded budget guardrail (${current_spend_usd:.4f} > ${self.max_run_budget_usd:.2f})")
            raise RuntimeError(
                f"Run {run_id} exceeded budget guardrail (${current_spend_usd:.4f} > ${self.max_run_budget_usd:.2f})"
            )

    @staticmethod
    def detect_prompt_injection(untrusted_text: str) -> List[str]:
        hits: List[str] = []
        for pat in INJECTION_PATTERNS:
            if re.search(pat, untrusted_text, flags=re.IGNORECASE):
                hits.append(pat)
        return hits

    @staticmethod
    def wrap_untrusted_data(untrusted_text: str) -> str:
        sanitized = untrusted_text.replace("</untrusted_customer_message>", "[escaped_tag]")
        return f"<untrusted_customer_message>\n{sanitized}\n</untrusted_customer_message>"

    @staticmethod
    def verify_money_invariant(
        *,
        amount: float,
        max_refundable: float,
        approval_limit: float,
        has_approval: bool,
    ) -> None:
        if amount < 0:
            raise ValueError(f"Negative monetary amount forbidden: {amount}")
        if round(amount, 2) > round(max_refundable, 2):
            raise ValueError(
                f"Guardrail R6 violation: attempted ${amount:.2f} > max refundable ${max_refundable:.2f}"
            )
        if round(amount, 2) > round(approval_limit, 2) and not has_approval:
            raise PermissionError(
                f"Guardrail R10 violation: ${amount:.2f} exceeds approval limit ${approval_limit:.2f} without approval"
            )
