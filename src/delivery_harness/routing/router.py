"""Routes pipeline stages and runtime calls to configured models & gateways."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, Optional

from delivery_harness.config import HarnessSettings
from delivery_harness.models import ModelGatewayConfig

logger = logging.getLogger("delivery_harness.routing.router")


MODEL_PRICING_PER_1K: Dict[str, tuple[float, float]] = {
    "gpt-4o": (0.0025, 0.0100),
    "gpt-4o-mini": (0.00015, 0.00060),
    "claude-3-5-sonnet-20241022": (0.0030, 0.0150),
    "gemini-2.5-pro": (0.00125, 0.0050),
    "gemini-2.5-flash": (0.000075, 0.00030),
    "deterministic-synthesizer": (0.0, 0.0),
}


@dataclass
class ModelEndpoint:
    stage: str
    harness_name: str
    model_name: str
    base_url: str
    api_key: str


@dataclass
class CompletionResult:
    text: str
    model: str
    harness: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    latency_ms: float


class ModelRouter:
    """Assigns distinct models/harnesses per stage (e.g., independent Examiner model)."""

    def __init__(self, settings: HarnessSettings) -> None:
        self.settings = settings
        logger.debug("Initialized ModelRouter (prefer_gateway=%s)", settings.harness_prefer_gateway)

    def resolve_stage(
        self,
        stage: str,
        gateway: Optional[ModelGatewayConfig] = None,
    ) -> ModelEndpoint:
        stage_models = {
            "discover": self.settings.model_discovery,
            "analyse": self.settings.model_planner,
            "plan": self.settings.model_planner,
            "implement": self.settings.model_builder,
            "verify_holdout": self.settings.model_examiner,
            "runtime_extract": self.settings.model_runtime_extractor,
        }
        chosen_model = stage_models.get(stage, self.settings.model_builder)

        # if stage == "implement":
        #     if self.settings.gemini_api_key:
        #         model_name = self.settings.gemini_builder_model or "gemini-2.5-flash"
        #         logger.debug("Resolved stage=implement exclusively to Gemini google-genai (model=%s)", model_name)
        #         return ModelEndpoint(
        #             stage=stage,
        #             harness_name="gemini-implement-agent",
        #             model_name=model_name,
        #             base_url="google-genai",
        #             api_key=self.settings.gemini_api_key,
        #         )
        #     logger.warning("Stage=implement requires GEMINI_API_KEY; falling back to deterministic-synthesizer")
        #     return ModelEndpoint(
        #         stage=stage,
        #         harness_name="local-implement-agent",
        #         model_name="deterministic-synthesizer",
        #         base_url="google-genai",
        #         api_key="",
        #     )

        if stage == "verify_holdout" and self.settings.examiner_llm_api_key:
            base_url = self.settings.examiner_llm_base_url
            logger.debug("Resolved stage=%s to independent examiner endpoint (model=%s, base_url=%s)", stage, chosen_model, base_url)
            return ModelEndpoint(
                stage=stage,
                harness_name="independent-examiner-agent",
                model_name=chosen_model,
                base_url=base_url,
                api_key=self.settings.examiner_llm_api_key,
            )

        if gateway and gateway.base_url and gateway.api_key and self.settings.harness_prefer_gateway:
            if gateway.models and chosen_model not in gateway.models:
                if stage == "verify_holdout" and len(gateway.models) > 1:
                    chosen_model = gateway.models[-1]
                else:
                    chosen_model = gateway.models[0]
            logger.debug("Resolved stage=%s to gateway endpoint (model=%s, base_url=%s)", stage, chosen_model, gateway.base_url)
            return ModelEndpoint(
                stage=stage,
                harness_name=f"gateway-{stage}-agent",
                model_name=chosen_model,
                base_url=gateway.base_url,
                api_key=gateway.api_key,
            )

        model_name = chosen_model if self.settings.default_llm_api_key else "deterministic-synthesizer"
        logger.debug(
            "Resolved stage=%s to local endpoint (model=%s, has_key=%s)",
            stage,
            model_name,
            bool(self.settings.default_llm_api_key),
        )
        return ModelEndpoint(
            stage=stage,
            harness_name=f"local-{stage}-agent",
            model_name=model_name,
            base_url=self.settings.default_llm_base_url,
            api_key=self.settings.default_llm_api_key,
        )

    @staticmethod
    def _chat_completion_sync(url: str, api_key: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        logger.debug("Sending chat completion request to %s (model=%s)", url, payload.get("model"))
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "verified-delivery-harness/1.0",
            },
        )

        try:
            with urllib.request.urlopen(req, timeout=180.0) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            setattr(exc, "_cached_body", body)
            logger.error(
                "HTTP %s error for url=%s model=%s: %s",
                exc.code,
                url,
                payload.get("model"),
                body,
            )
            raise
        except Exception:
            logger.exception("HTTP chat completion request failed for url=%s model=%s", url, payload.get("model"))
            raise

    @staticmethod
    def _gemini_generate_sync(
        api_key: str,
        model_name: str,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.0,
        max_tokens: Optional[int] = None,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from google import genai
        from google.genai import types

        logger.debug("Sending Gemini generate_content request (model=%s)", model_name)
        client = genai.Client(api_key=api_key)
        cfg_kwargs: Dict[str, Any] = {
            "system_instruction": system_prompt,
            "temperature": temperature,
            "tool_config": types.ToolConfig(
                function_calling_config=types.FunctionCallingConfig(mode="NONE")
            ),
        }
        if max_tokens is not None:
            cfg_kwargs["max_output_tokens"] = max(max_tokens, 16384)
        else:
            cfg_kwargs["max_output_tokens"] = 16384
        if response_format and response_format.get("type") == "json_object":
            cfg_kwargs["response_mime_type"] = "application/json"

        resp = client.models.generate_content(
            model=model_name,
            contents=user_prompt,
            config=types.GenerateContentConfig(**cfg_kwargs),
        )
        text = resp.text or ""
        usage = getattr(resp, "usage_metadata", None)
        p_tok = int(getattr(usage, "prompt_token_count", 0) or (len(user_prompt) // 4))
        c_tok = int(getattr(usage, "candidates_token_count", 0) or (len(text) // 4))
        finish_reason = None
        candidates = getattr(resp, "candidates", None) or []
        if candidates:
            fr = getattr(candidates[0], "finish_reason", None)
            finish_reason = str(fr.value if hasattr(fr, "value") else fr) if fr is not None else None

        return {
            "choices": [{"message": {"content": text}, "finish_reason": finish_reason}],
            "usage": {"prompt_tokens": p_tok, "completion_tokens": c_tok},
        }

    @staticmethod
    def _normalize_chat_url(url: str) -> str:
        """Normalize a model base URL to a chat/completions endpoint.

        Base URLs like ``https://integrate.api.nvidia.com/v1`` or
        ``https://api.openai.com/v1`` are upgraded to ``.../v1/chat/completions``
        so they never trigger HTTP 404/405 on the models path.
        """
        base = url.rstrip("/")
        if base.endswith("/v1") and not base.endswith("/chat/completions"):
            base = base + "/chat/completions"
        return base

    @staticmethod
    def _extract_rate_limit_wait(exc: urllib.error.HTTPError) -> Optional[float]:
        """Returns seconds to wait on HTTP 429, or None if the request cannot fit within the TPM limit."""
        if exc.code != 429:
            return None
        body = str(getattr(exc, "_cached_body", "") or "")
        tpm_match = re.search(r"Limit\s+(\d+),\s*Used\s+\d+,\s*Requested\s+(\d+)", body)
        if tpm_match and int(tpm_match.group(2)) > int(tpm_match.group(1)):
            return None
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        if retry_after:
            try:
                return min(max(float(retry_after) + 0.5, 1.0), 45.0)
            except ValueError:
                pass
        msg_match = re.search(r"try again in\s+([0-9]+(?:\.[0-9]+)?)s", body, flags=re.IGNORECASE)
        if msg_match:
            return min(max(float(msg_match.group(1)) + 0.5, 1.0), 45.0)
        return 5.0

    async def complete(
        self,
        stage: str,
        system_prompt: str,
        user_prompt: str,
        *,
        gateway: Optional[ModelGatewayConfig] = None,
        temperature: float = 0.0,
        max_tokens: Optional[int] = 4096,
        response_format: Optional[Dict[str, Any]] = None,
        fallback_fn: Optional[Any] = None,
    ) -> CompletionResult:
        endpoint = self.resolve_stage(stage, gateway=gateway)
        t0 = time.perf_counter()

        if not endpoint.api_key or endpoint.model_name == "deterministic-synthesizer":
            if fallback_fn is not None:
                logger.info("Stage=%s using deterministic fallback (no API key or deterministic-synthesizer configured)", stage)
                text = fallback_fn()
                elapsed = (time.perf_counter() - t0) * 1000.0
                return CompletionResult(
                    text=text,
                    model="deterministic-synthesizer",
                    harness=endpoint.harness_name,
                    prompt_tokens=0,
                    completion_tokens=0,
                    cost_usd=0.0,
                    latency_ms=elapsed,
                )
            logger.error("No API key configured for stage=%s and no fallback provided", stage)
            raise RuntimeError(f"No API key configured for stage '{stage}' and no fallback provided.")

        if endpoint.base_url == "google-genai":
            logger.info("Invoking Gemini model=%s for stage=%s via google-genai", endpoint.model_name, stage)
            try:
                data = await asyncio.to_thread(
                    self._gemini_generate_sync,
                    endpoint.api_key,
                    endpoint.model_name,
                    system_prompt,
                    user_prompt,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    response_format=response_format,
                )
            except Exception:
                if fallback_fn is not None:
                    logger.exception("Gemini completion failed for stage=%s model=%s; invoking fallback_fn", stage, endpoint.model_name)
                    text = fallback_fn()
                    elapsed = (time.perf_counter() - t0) * 1000.0
                    return CompletionResult(
                        text=text,
                        model="deterministic-synthesizer",
                        harness=endpoint.harness_name,
                        prompt_tokens=0,
                        completion_tokens=0,
                        cost_usd=0.0,
                        latency_ms=elapsed,
                    )
                logger.exception("Gemini completion failed for stage=%s model=%s with no fallback; re-raising", stage, endpoint.model_name)
                raise
            choice = data["choices"][0]
            msg = choice.get("message") or {}
            raw_content = msg.get("content")
            if raw_content is None:
                logger.warning(
                    "Model response content is None for stage=%s model=%s (finish_reason=%s); "
                    "model likely exhausted max_tokens during reasoning",
                    stage,
                    endpoint.model_name,
                    choice.get("finish_reason"),
                )
                raw_content = ""
            text = str(raw_content)
            finish_reason = choice.get("finish_reason")
            usage = data.get("usage") or {}
            p_tok = int(usage["prompt_tokens"]) if usage.get("prompt_tokens") is not None else len(user_prompt) // 4
            c_tok = int(usage["completion_tokens"]) if usage.get("completion_tokens") is not None else len(text) // 4
            in_rate, out_rate = MODEL_PRICING_PER_1K.get(endpoint.model_name, (0.000075, 0.0003))
            cost = (p_tok / 1000.0) * in_rate + (c_tok / 1000.0) * out_rate
            elapsed = (time.perf_counter() - t0) * 1000.0
            logger.info(
                "Completed stage=%s model=%s finish_reason=%s tokens=(%d in, %d out) cost=$%.6f latency=%.1fms",
                stage,
                endpoint.model_name,
                finish_reason,
                p_tok,
                c_tok,
                round(cost, 6),
                elapsed,
            )
            if finish_reason and finish_reason.lower() in ("length", "max_tokens"):
                logger.warning(
                    "Gemini response for stage=%s model=%s was truncated (finish_reason=%s, completion_tokens=%d)",
                    stage,
                    endpoint.model_name,
                    finish_reason,
                    c_tok,
                )
            return CompletionResult(
                text=text,
                model=endpoint.model_name,
                harness=endpoint.harness_name,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                cost_usd=round(cost, 6),
                latency_ms=elapsed,
            )

        url = self._normalize_chat_url(endpoint.base_url)
        payload: Dict[str, Any] = {
            "model": endpoint.model_name,
            "temperature": temperature,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if response_format is not None:
            payload["response_format"] = response_format
        if "openrouter.ai" in url.lower():
            payload["reasoning"] = {"enabled": False}
        logger.info("Invoking model=%s for stage=%s via harness=%s", endpoint.model_name, stage, endpoint.harness_name)
        
        try:
            data: Optional[Dict[str, Any]] = None
            for rate_attempt in range(3):
                try:
                    data = await asyncio.to_thread(self._chat_completion_sync, url, endpoint.api_key, payload)
                    break
                except urllib.error.HTTPError as exc:
                    body = str(getattr(exc, "_cached_body", "") or "")
                    if exc.code == 400 and "DEGRADED" in body:
                        logger.warning(
                            "DEGRADED 400 for stage=%s model=%s; not retrying with compatibility defaults against the same broken model",
                            stage,
                            endpoint.model_name,
                        )
                        raise
                    if exc.code in (400, 422) and (
                        "response_format" in payload or "reasoning" in payload or (payload.get("max_tokens", 0) > 16384)
                    ) and "DEGRADED" not in body:
                        logger.warning(
                            "Gateway rejected optional/token params with HTTP %s for model=%s; retrying with compatibility defaults",
                            exc.code,
                            endpoint.model_name,
                        )
                        payload.pop("response_format", None)
                        payload.pop("reasoning", None)
                        if payload.get("max_tokens", 0) > 16384:
                            payload["max_tokens"] = 16384
                        data = await asyncio.to_thread(self._chat_completion_sync, url, endpoint.api_key, payload)

                        break
                    wait_s = self._extract_rate_limit_wait(exc)
                    if wait_s is not None and rate_attempt < 2:
                        logger.warning(
                            "Rate limited (HTTP 429) on stage=%s model=%s; waiting %.2fs before retry (%d/2)",
                            stage,
                            endpoint.model_name,
                            wait_s,
                            rate_attempt + 1,
                        )
                        await asyncio.sleep(wait_s)
                        continue
                    raise
            assert data is not None
        except urllib.error.HTTPError as exc:
            body = str(getattr(exc, "_cached_body", "") or "")
            fb_model = self.settings.fallback_llm_model
            if (exc.code in (429, 404) or (exc.code == 400 and "DEGRADED" in body)) and fb_model and fb_model != payload.get("model"):
                try:
                    fb_payload = dict(payload)
                    fb_payload["model"] = fb_model
                    fb_url = self._normalize_chat_url(self.settings.fallback_llm_base_url or endpoint.base_url)
                    fb_key = self.settings.fallback_llm_api_key or endpoint.api_key
                    logger.warning(
                        "HTTP %s on stage=%s model=%s; retrying once against fallback model=%s",
                        exc.code,
                        stage,
                        endpoint.model_name,
                        fb_model,
                    )
                    data = await asyncio.to_thread(self._chat_completion_sync, fb_url, fb_key, fb_payload)
                except Exception:
                    raise
            else:
                raise

            with open(f"last_model_response_{stage}.json", "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            choice = data["choices"][0]
            msg = choice.get("message") or {}
            raw_content = msg.get("content")
            if raw_content is None:
                logger.warning(
                    "Model response content is None for stage=%s model=%s (finish_reason=%s); "
                    "model likely exhausted max_tokens during reasoning",
                    stage,
                    endpoint.model_name,
                    choice.get("finish_reason"),
                )
                raw_content = ""
            text = str(raw_content)
            finish_reason = choice.get("finish_reason")
            usage = data.get("usage") or {}
            p_tok = int(usage["prompt_tokens"]) if usage.get("prompt_tokens") is not None else len(user_prompt) // 4
            c_tok = int(usage["completion_tokens"]) if usage.get("completion_tokens") is not None else len(text) // 4
            details = usage.get("completion_tokens_details") or {}
            r_tok = int(details.get("reasoning_tokens", 0) or 0)
            v_tok = max(0, c_tok - r_tok)
            in_rate, out_rate = MODEL_PRICING_PER_1K.get(endpoint.model_name, (0.001, 0.002))
            cost = (p_tok / 1000.0) * in_rate + (c_tok / 1000.0) * out_rate
            elapsed = (time.perf_counter() - t0) * 1000.0
            logger.info(
                "Completed stage=%s model=%s finish_reason=%s tokens=(%d in, %d out [reasoning=%d, visible=%d]) cost=$%.6f latency=%.1fms",
                stage,
                endpoint.model_name,
                finish_reason,
                p_tok,
                c_tok,
                r_tok,
                v_tok,
                round(cost, 6),
                elapsed,
            )
            if finish_reason == "length":
                logger.warning(
                    "Model response for stage=%s model=%s was truncated (finish_reason=length, completion_tokens=%d)",
                    stage,
                    endpoint.model_name,
                    c_tok,
                )
            return CompletionResult(
                text=text,
                model=endpoint.model_name,
                harness=endpoint.harness_name,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                cost_usd=round(cost, 6),
                latency_ms=elapsed,
            )
        except Exception:
            if fallback_fn is not None:
                logger.exception("LLM completion failed for stage=%s model=%s; invoking fallback_fn", stage, endpoint.model_name)
                text = fallback_fn()
                elapsed = (time.perf_counter() - t0) * 1000.0
                return CompletionResult(
                    text=text,
                    model="deterministic-synthesizer",
                    harness=endpoint.harness_name,
                    prompt_tokens=0,
                    completion_tokens=0,
                    cost_usd=0.0,
                    latency_ms=elapsed,
                )
            logger.exception("LLM completion failed for stage=%s model=%s with no fallback; re-raising", stage, endpoint.model_name)
            raise