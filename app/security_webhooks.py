"""Reusable incoming webhook HMAC-SHA256 signature & replay protection verifier."""

import hashlib
import hmac
import time

from fastapi import HTTPException, Request

from app import config as _config

DEFAULT_MAX_AGE_SECONDS = 300


class WebhookVerificationError(ValueError):
    """Raised when a webhook request is unsigned, stale, or has an invalid signature."""


def compute_webhook_signature(secret: str, timestamp: int | str, raw_body: bytes) -> str:
    """Compute canonical `sha256=<hex>` HMAC-SHA256 over `<timestamp>.<raw_body>`."""
    ts_bytes = str(timestamp).encode("utf-8")
    payload = ts_bytes + b"." + raw_body
    digest = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_webhook_signature(
    raw_body: bytes,
    signature_header: str | None,
    timestamp_header: str | None,
    secret: str | None,
    *,
    max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS,
    now_ts: int | None = None,
) -> bool:
    """Verify HMAC-SHA256 signature (constant-time) and timestamp freshness.

    Raises WebhookVerificationError on any missing, stale, or tampered input.
    """
    clean_secret = (secret or "").strip()
    if not clean_secret:
        raise WebhookVerificationError("Webhook secret is not configured.")
    sig = (signature_header or "").strip()
    ts_raw = (timestamp_header or "").strip()
    if not sig or not ts_raw:
        raise WebhookVerificationError("Missing webhook signature or timestamp header.")
    try:
        ts_val = int(ts_raw)
    except ValueError as exc:
        raise WebhookVerificationError("Invalid webhook timestamp header.") from exc

    current = int(time.time()) if now_ts is None else int(now_ts)
    if abs(current - ts_val) > max(1, int(max_age_seconds)):
        raise WebhookVerificationError("Webhook timestamp expired or outside replay window.")

    expected = compute_webhook_signature(clean_secret, ts_val, raw_body)
    expected_hex = expected.removeprefix("sha256=")
    provided = sig.removeprefix("sha256=").strip().lower()
    if not provided or not hmac.compare_digest(provided, expected_hex.lower()):
        raise WebhookVerificationError("Invalid webhook signature.")
    return True


async def require_verified_webhook(request: Request) -> bytes:
    """FastAPI dependency validating incoming webhook HMAC-SHA256 & replay window."""
    raw_body = await request.body()
    sig_hdr = request.headers.get("x-webhook-signature") or request.headers.get("x-signature-256")
    ts_hdr = request.headers.get("x-webhook-timestamp") or request.headers.get("x-signature-timestamp")
    secret = (_config.WEBHOOK_SECRET or "").strip()
    try:
        verify_webhook_signature(raw_body, sig_hdr, ts_hdr, secret)
    except WebhookVerificationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    return raw_body
