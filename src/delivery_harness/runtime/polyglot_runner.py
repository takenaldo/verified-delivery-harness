"""Language-agnostic subprocess runner speaking stdio_jsonrpc_v1 for any generated product."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from delivery_harness.models import DeliveryStatus
from delivery_harness.world.client import WorldClient


MAX_CONSECUTIVE_NOISE_LINES = 200


def _normalize_python_cmd(cmd: List[str]) -> List[str]:
    if cmd and cmd[0] in ("python", "python3"):
        return [sys.executable, *cmd[1:]]
    return cmd


def _parse_json_line(raw_line: bytes) -> Optional[Dict[str, Any]]:
    text = raw_line.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


@dataclass
class ProductManifest:
    product_id: str
    version: str
    language: str
    rationale: str
    run_command: List[str]
    test_language: str
    test_command: Optional[List[str]] = None
    build_command: Optional[List[str]] = None
    protocol: str = "stdio_jsonrpc_v1"

    @classmethod
    def load(cls, repo_dir: Path) -> "ProductManifest":
        manifest_path = repo_dir / "product.manifest.json"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return cls(
            product_id=str(data["product_id"]),
            version=str(data["version"]),
            language=str(data["language"]),
            rationale=str(data.get("rationale", "")),
            run_command=_normalize_python_cmd([str(x) for x in data["run_command"]]),
            test_language=str(data.get("test_language", data["language"])),
            test_command=_normalize_python_cmd([str(x) for x in data["test_command"]]) if data.get("test_command") else None,
            build_command=_normalize_python_cmd([str(x) for x in data["build_command"]]) if data.get("build_command") else None,
            protocol=str(data.get("protocol", "stdio_jsonrpc_v1")),
        )


def run_build_check(repo_dir: Path, manifest: ProductManifest, timeout: float = 60.0) -> None:
    """Executes the product's language-specific build/syntax check."""
    if manifest.build_command:
        proc = subprocess.run(
            manifest.build_command,
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Build failed ({manifest.language}): {proc.stderr.strip() or proc.stdout.strip()}"
            )


@dataclass
class PolyglotProcessRunner:
    """Manages a live subprocess for a generated product in ANY programming language."""

    repo_dir: Path
    manifest: ProductManifest
    world: WorldClient
    _proc: Optional[asyncio.subprocess.Process] = None
    _io_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def version(self) -> str:
        return self.manifest.version

    @property
    def language(self) -> str:
        return self.manifest.language

    async def start(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            return
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["WORLD_MCP_URL"] = self.world.mcp_url
        if self.world.mcp_url and not self.world.mcp_url.startswith("sandbox://"):
            env["RUNTIME_STATE_PATH"] = str((self.repo_dir / "runtime_state.json").resolve())
        if self.world.app_token:
            env["WORLD_APP_TOKEN"] = self.world.app_token
        env.pop("WORLD_FACTORY_TOKEN", None)

        self._proc = await asyncio.create_subprocess_exec(
            *self.manifest.run_command,
            cwd=str(self.repo_dir),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )

    async def _send_reply(self, reply: Dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write((json.dumps(reply, default=str) + "\n").encode("utf-8"))
        await self._proc.stdin.drain()

    async def health_check(self) -> bool:
        await self.start()
        assert self._proc is not None
        if self._proc.returncode is not None:
            return False
        async with self._io_lock:
            req_id = f"ping-{uuid.uuid4().hex[:8]}"
            msg = json.dumps({"id": req_id, "method": "health", "params": {}}) + "\n"
            assert self._proc.stdin is not None and self._proc.stdout is not None
            self._proc.stdin.write(msg.encode("utf-8"))
            await self._proc.stdin.drain()

            deadline = asyncio.get_running_loop().time() + 10.0
            noise_count = 0
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return False
                try:
                    raw_line = await asyncio.wait_for(self._proc.stdout.readline(), timeout=remaining)
                except asyncio.TimeoutError:
                    return False
                if not raw_line:
                    return False

                resp = _parse_json_line(raw_line)
                if resp is None:
                    noise_count += 1
                    if noise_count <= 3:
                        preview = raw_line.decode("utf-8", errors="replace").strip()[:120]
                        if preview:
                            print(f"[polyglot_runner] ignoring non-JSON health line: {preview!r}", file=sys.stderr, flush=True)
                    if noise_count > MAX_CONSECUTIVE_NOISE_LINES:
                        return False
                    continue

                if resp.get("id") != req_id:
                    continue
                if "error" in resp:
                    return False
                res = resp.get("result")
                if isinstance(res, dict):
                    return bool(res.get("ok", True))
                if isinstance(res, bool):
                    return res
                return False

    async def handle_delivery(self, kind: str, virtual_now: str, payload: Dict[str, Any]) -> Tuple[DeliveryStatus, str]:
        await self.start()
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None

        async with self._io_lock:
            req_id = f"deliv-{uuid.uuid4().hex[:12]}"
            envelope = {
                "id": req_id,
                "method": "deliver",
                "params": {
                    "kind": kind,
                    "virtual_now": virtual_now,
                    "payload": payload,
                },
            }
            self._proc.stdin.write((json.dumps(envelope) + "\n").encode("utf-8"))
            await self._proc.stdin.drain()

            noise_count = 0
            while True:
                raw_line = await self._proc.stdout.readline()
                if not raw_line:
                    stderr_out = ""
                    if self._proc.stderr:
                        err_bytes = await self._proc.stderr.read()
                        stderr_out = err_bytes.decode("utf-8", errors="replace")
                    raise RuntimeError(
                        f"Product process ({self.manifest.language}) exited unexpectedly: {stderr_out}"
                    )

                msg = _parse_json_line(raw_line)
                if msg is None:
                    noise_count += 1
                    if noise_count <= 3:
                        preview = raw_line.decode("utf-8", errors="replace").strip()[:120]
                        if preview:
                            print(f"[polyglot_runner] ignoring non-JSON stdout line: {preview!r}", file=sys.stderr, flush=True)
                    if noise_count > MAX_CONSECUTIVE_NOISE_LINES:
                        raise RuntimeError(
                            f"Product process ({self.manifest.language}) emitted >{MAX_CONSECUTIVE_NOISE_LINES} non-protocol stdout lines"
                        )
                    continue

                noise_count = 0

                # Reverse tool call from product process -> harness WorldClient bridge
                if msg.get("method") == "world.call":
                    call_id = msg.get("id")
                    params = msg.get("params")
                    if not isinstance(params, dict):
                        await self._send_reply(
                            {
                                "id": call_id,
                                "error": f"Expected dict params for world.call, got {type(params).__name__}",
                            }
                        )
                        continue

                    tool_name = str(params.get("tool_name") or params.get("name") or "").strip()
                    if not tool_name:
                        await self._send_reply({"id": call_id, "error": "Missing tool_name in world.call params"})
                        continue

                    raw_args = params.get("arguments")
                    if raw_args is None:
                        arguments: Dict[str, Any] = {}
                    elif isinstance(raw_args, dict):
                        arguments = dict(raw_args)
                    elif isinstance(raw_args, str):
                        try:
                            parsed_args = json.loads(raw_args)
                        except json.JSONDecodeError:
                            parsed_args = None
                        if not isinstance(parsed_args, dict):
                            await self._send_reply(
                                {
                                    "id": call_id,
                                    "error": f"Expected dict arguments for world.call '{tool_name}', got invalid string",
                                }
                            )
                            continue
                        arguments = parsed_args
                    else:
                        await self._send_reply(
                            {
                                "id": call_id,
                                "error": f"Expected dict arguments for world.call '{tool_name}', got {type(raw_args).__name__}",
                            }
                        )
                        continue

                    idem_key = params.get("idempotency_key")
                    try:
                        tool_res = await self.world.call_with_retry(
                            tool_name,
                            arguments,
                            idempotency_key=str(idem_key) if idem_key is not None else None,
                        )
                        reply = {"id": call_id, "result": tool_res}
                    except Exception as exc:
                        reply = {"id": call_id, "error": str(exc)}
                    await self._send_reply(reply)
                    continue

                if msg.get("id") == req_id:
                    if "error" in msg:
                        raise RuntimeError(f"Product app error: {msg['error']}")
                    result = msg.get("result")
                    if not isinstance(result, dict):
                        raise RuntimeError(
                            f"Expected dict result from product app, got {type(result).__name__}: {result!r}"
                        )
                    status_raw = str(result.get("status", "handled")).strip().lower()
                    try:
                        status = DeliveryStatus(status_raw)
                    except ValueError as exc:
                        raise RuntimeError(
                            f"Invalid delivery status {status_raw!r} from product app; expected handled|deferred|rejected"
                        ) from exc
                    summary = str(result.get("summary", ""))
                    return status, summary

    async def stop(self) -> None:
        if self._proc is None:
            return
        if self._proc.returncode is None:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                self._proc.kill()
                await self._proc.wait()
        self._proc = None