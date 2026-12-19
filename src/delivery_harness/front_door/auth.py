"""Standard Webhooks (whsec_...) & Bearer/HMAC authentication for Front Door callers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from typing import Mapping, Optional, Tuple


def _decode_whsec_key(secret: str) -> bytes:
    cleaned = secret.strip()
    if cleaned.startswith("whsec_"):
        return base64.b64decode(cleaned[len("whsec_") :])
    return cleaned.encode("utf-8")


def build_standard_webhook_headers(
    secret: str,
    raw_body: bytes,
    webhook_id: Optional[str] = None,
    timestamp: Optional[int] = None,
) -> dict[str, str]:
    """Build Standard Webhooks headers (webhook-id, webhook-timestamp, webhook-signature)."""
    wid = webhook_id or f"msg_{int(time.time() * 1000)}"
    ts = int(timestamp if timestamp is not None else time.time())
    key = _decode_whsec_key(secret)
    signed = f"{wid}.{ts}.".encode("utf-8") + raw_body
    sig_b64 = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode("ascii")
    return {
        "webhook-id": wid,
        "webhook-timestamp": str(ts),
        "webhook-signature": f"v1,{sig_b64}",
    }


def verify_standard_webhook(
    *,
    secret: str,
    headers: Mapping[str, str],
    raw_body: bytes,
    tolerance_seconds: int = 300,
    now_ts: Optional[int] = None,
) -> str:
    """Verify Standard Webhooks headers and timestamp freshness; returns webhook-id."""
    norm = {k.lower(): v for k, v in headers.items()}
    wh_id = norm.get("webhook-id", "").strip()
    wh_ts = norm.get("webhook-timestamp", "").strip()
    wh_sig = norm.get("webhook-signature", "").strip()

    if not wh_id or not wh_ts or not wh_sig:
        raise PermissionError(
            "Missing required Standard Webhooks headers (webhook-id, webhook-timestamp, webhook-signature)"
        )

    try:
        ts = int(wh_ts)
    except ValueError as exc:
        raise ValueError("Invalid webhook-timestamp header") from exc

    current_ts = int(now_ts if now_ts is not None else time.time())
    if abs(current_ts - ts) > tolerance_seconds:
        raise PermissionError(f"Stale webhook timestamp: delta={abs(current_ts - ts)}s > {tolerance_seconds}s")

    if now_ts is None and secret.strip().startswith("whsec_"):
        try:
            from standardwebhooks.webhooks import Webhook  # type: ignore

            wh = Webhook(secret.strip())
            wh.verify(raw_body, dict(norm))
            return wh_id
        except ImportError:
            pass
        except Exception as exc:
            raise PermissionError(f"Standard Webhooks verification failed: {exc}") from exc

    key = _decode_whsec_key(secret)
    signed_payload = f"{wh_id}.{wh_ts}.".encode("utf-8") + raw_body
    expected_b64 = base64.b64encode(hmac.new(key, signed_payload, hashlib.sha256).digest()).decode("ascii")

    for entry in wh_sig.split():
        if "," not in entry:
            continue
        version, sig_val = entry.split(",", 1)
        if version == "v1" and hmac.compare_digest(sig_val, expected_b64):
            return wh_id

    raise PermissionError("Invalid Standard Webhooks signature")


def compute_caller_signature(secret: str, timestamp: int, raw_body: bytes) -> str:
    """Compute v1 hex HMAC-SHA256 of '<t>.<raw_body>'."""
    message = f"{timestamp}.".encode("utf-8") + raw_body
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def build_auth_headers(
    secret: str,
    raw_body: bytes,
    timestamp: Optional[int] = None,
    include_hmac: bool = True,
) -> dict[str, str]:
    """Build authentication headers for either HMAC-enabled or Bearer-only callers."""
    headers = {"Authorization": f"Bearer {secret}"}
    if include_hmac:
        ts = int(timestamp if timestamp is not None else time.time())
        sig = compute_caller_signature(secret, ts, raw_body)
        headers["X-SimHours-Signature"] = f"t={ts},v1={sig}"
    return headers


def parse_signature_header(header_value: str) -> Tuple[int, str]:
    parts = {}
    for item in header_value.split(","):
        if "=" not in item:
            continue
        k, v = item.strip().split("=", 1)
        parts[k.strip()] = v.strip()
    if "t" not in parts or "v1" not in parts:
        raise ValueError("Malformed signature header; expected t=<ts>,v1=<hex>")
    return int(parts["t"]), parts["v1"]


def verify_incoming_request(
    *,
    secret: str,
    authorization_header: Optional[str],
    signature_header: Optional[str],
    raw_body: bytes,
    headers: Optional[Mapping[str, str]] = None,
    require_auth: bool = True,
    require_hmac: bool = True,
    tolerance_seconds: int = 300,
    now_ts: Optional[int] = None,
) -> Optional[str]:
    """Validate Standard Webhooks headers (preferred) or Bearer + HMAC fallback."""
    if not require_auth:
        if headers:
            norm = {k.lower(): v for k, v in headers.items()}
            return norm.get("webhook-id", "").strip() or None
        return None

    norm_headers = {k.lower(): v for k, v in (headers or {}).items()}
    has_std_webhook = any(
        k in norm_headers for k in ("webhook-signature", "webhook-id", "webhook-timestamp")
    )
    if has_std_webhook:
        return verify_standard_webhook(
            secret=secret,
            headers=norm_headers,
            raw_body=raw_body,
            tolerance_seconds=tolerance_seconds,
            now_ts=now_ts,
        )

    if not authorization_header or not authorization_header.startswith("Bearer "):
        raise PermissionError("Missing Standard Webhooks headers or Authorization Bearer header")
    token = authorization_header[len("Bearer ") :].strip()
    if not hmac.compare_digest(token, secret):
        raise PermissionError("Invalid bearer token")

    if not require_hmac and not signature_header:
        return None

    if not signature_header:
        raise PermissionError("Missing signature header")
    ts, provided_sig = parse_signature_header(signature_header)
    current_ts = int(now_ts if now_ts is not None else time.time())
    if abs(current_ts - ts) > tolerance_seconds:
        raise PermissionError(f"Stale request timestamp: delta={abs(current_ts - ts)}s > {tolerance_seconds}s")

    expected_sig = compute_caller_signature(secret, ts, raw_body)
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise PermissionError("Invalid HMAC-SHA256 signature digest")
    return None