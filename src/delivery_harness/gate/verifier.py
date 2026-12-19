"""Release gate combining practice_reset, isolated holdout tests, and pass^k checks."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from delivery_harness.examiner.holdout import HoldoutReport, IsolatedExaminer
from delivery_harness.models import ModelGatewayConfig, ProductMold
from delivery_harness.world.client import WorldClient

logger = logging.getLogger("delivery_harness.gate.verifier")


class ReleaseGate:
    """Blocks release unless all holdout checks, formal invariants, and pass^k trials succeed."""

    def __init__(self, examiner: IsolatedExaminer, pass_k: int = 2) -> None:
        self.examiner = examiner
        self.pass_k = pass_k

    async def verify_release(
        self,
        *,
        mold: ProductMold,
        repo_dir: Path,
        world: WorldClient,
        sandbox_world_factory: Callable[[Dict[str, Any]], Tuple[WorldClient, Callable[[], Dict[str, Any]]]],
        gateway: Optional[ModelGatewayConfig] = None,
    ) -> HoldoutReport:
        try:
            await world.practice_reset()
        except Exception as exc:
            logger.warning("practice_reset failed before verification (continuing): %s", exc)

        last_report: HoldoutReport | None = None
        for trial in range(self.pass_k):
            logger.info("Running verification trial %d/%d for %s@%s", trial + 1, self.pass_k, mold.product_id, mold.version)
            report = await self.examiner.evaluate_generated_repo(
                mold=mold,
                repo_dir=repo_dir,
                sandbox_world_factory=sandbox_world_factory,
                gateway=gateway,
                run_mutation_audit=(trial == 0),
            )
            last_report = report
            if not report.passed:
                logger.warning("Verification trial %d/%d failed for %s@%s: %s", trial + 1, self.pass_k, mold.product_id, mold.version, report.failures)
                return report

        assert last_report is not None
        return last_report