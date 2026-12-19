"""Structured telemetry logger and automated issue creator for runtime anomalies."""

from __future__ import annotations

import logging
from typing import Any, Dict, List

from delivery_harness.repo_manager.manager import ProductRepoManager

logger = logging.getLogger("delivery_harness.watching")


class TelemetryWatcher:
    """Records operational telemetry and turns runtime errors into repository issues."""

    def __init__(self, repo_manager: ProductRepoManager) -> None:
        self.repo_manager = repo_manager
        self.events: List[Dict[str, Any]] = []

    def record_event(self, event_type: str, details: Dict[str, Any]) -> None:
        entry = {"event_type": event_type, **details}
        self.events.append(entry)
        logger.info("telemetry.%s %s", event_type, details)

    def report_runtime_anomaly(self, product_id: str, request_id: str, error_msg: str) -> int:
        self.record_event(
            "runtime_anomaly",
            {"product_id": product_id, "request_id": request_id, "error": error_msg},
        )
        return self.repo_manager.create_issue(
            product_id,
            title=f"Runtime anomaly on delivery {request_id}",
            body=f"Observed runtime error during live delivery `{request_id}`:\n\n```\n{error_msg}\n```",
            labels=["bug", "auto-watched"],
        )
