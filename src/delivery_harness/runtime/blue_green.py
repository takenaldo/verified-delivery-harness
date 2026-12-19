"""Blue-Green version manager orchestrating live polyglot product processes."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from delivery_harness.models import DeliveryStatus, ProductMold
from delivery_harness.runtime.polyglot_runner import PolyglotProcessRunner, ProductManifest
from delivery_harness.world.client import WorldClient

logger = logging.getLogger("delivery_harness.runtime.blue_green")


@dataclass
class DeployedSlot:
    product_id: str
    version: str
    runner: PolyglotProcessRunner
    healthy: bool = True
    in_flight: int = 0
    served_count: int = 0


@dataclass
class BlueGreenRuntimeManager:
    """Runs blue and green product versions side-by-side in any language and switches traffic atomically."""

    slots: Dict[Tuple[str, str], DeployedSlot] = field(default_factory=dict)
    active_version: Dict[str, str] = field(default_factory=dict)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def deploy_and_promote(
        self,
        *,
        mold: ProductMold,
        repo_dir: Path,
        world_mcp_url: str,
        app_token: str,
    ) -> DeployedSlot:
        scoped_world = WorldClient(
            mcp_url=world_mcp_url,
            factory_token=None,
            app_token=app_token,
        )
        manifest = ProductManifest.load(repo_dir)
        runner = PolyglotProcessRunner(repo_dir=repo_dir, manifest=manifest, world=scoped_world)
        logger.info("Deploying %s@%s (language=%s)", mold.product_id, mold.version, manifest.language)
        await runner.start()

        new_slot = DeployedSlot(
            product_id=mold.product_id,
            version=mold.version,
            runner=runner,
            healthy=True,
        )

        if not await self._health_check(new_slot):
            logger.error("Health check failed for %s@%s (%s)", mold.product_id, mold.version, manifest.language)
            await runner.stop()
            raise RuntimeError(f"Health check failed for {mold.product_id}@{mold.version} ({manifest.language})")

        async with self._lock:
            old_ver = self.active_version.get(mold.product_id)
            self.slots[(mold.product_id, mold.version)] = new_slot
            self.active_version[mold.product_id] = mold.version
        logger.info("Promoted %s@%s to active (previous=%s)", mold.product_id, mold.version, old_ver)

        if old_ver and old_ver != mold.version:
            old_slot = self.slots.get((mold.product_id, old_ver))
            if old_slot:
                for _ in range(50):
                    if old_slot.in_flight <= 0:
                        break
                    await asyncio.sleep(0.01)
                await old_slot.runner.stop()

        return new_slot

    @staticmethod
    async def _health_check(slot: DeployedSlot) -> bool:
        return slot.healthy and await slot.runner.health_check()

    async def acquire_active_slot(self, product_id: str) -> DeployedSlot:
        async with self._lock:
            ver = self.active_version.get(product_id)
            if not ver:
                raise KeyError(f"No live version deployed for product '{product_id}'")
            slot = self.slots[(product_id, ver)]
            slot.in_flight += 1
            return slot

    async def release_slot(self, slot: DeployedSlot) -> None:
        async with self._lock:
            slot.in_flight = max(0, slot.in_flight - 1)
            slot.served_count += 1

    async def invoke_slot(
        self, slot: DeployedSlot, kind: str, virtual_now: str, payload: Dict[str, Any]
    ) -> Tuple[DeliveryStatus, str]:
        return await slot.runner.handle_delivery(kind, virtual_now, payload)

    def get_active_version(self, product_id: str) -> Optional[str]:
        return self.active_version.get(product_id)

    async def shutdown_all(self) -> None:
        for slot in self.slots.values():
            await slot.runner.stop()