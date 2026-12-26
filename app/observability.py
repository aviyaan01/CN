"""Error tracking (optional Sentry) and structured JSON logging for NetChat."""

from datetime import datetime, timezone
import json
import sys
import traceback
from typing import Any

from app import config as _config

try:
    import sentry_sdk
    from sentry_sdk.integrations.fastapi import FastApiIntegration
except ImportError:  # pragma: no cover - optional dependency
    sentry_sdk = None  # type: ignore[assignment]
    FastApiIntegration = None  # type: ignore[assignment]

_sentry_initialized = False


def init_sentry() -> bool:
    """Initialize Sentry only when SENTRY_DSN is configured. Returns True if active."""
    global _sentry_initialized
    dsn = (_config.SENTRY_DSN or "").strip()
    if not dsn or sentry_sdk is None or FastApiIntegration is None:
        return False
    if _sentry_initialized:
        return True
    sentry_sdk.init(
        dsn=dsn,
        environment=(_config.ENVIRONMENT or "production").strip() or "production",
        traces_sample_rate=float(_config.SENTRY_TRACES_SAMPLE_RATE),
        send_default_pii=False,
        integrations=[FastApiIntegration()],
    )
    _sentry_initialized = True
    return True


def is_sentry_active() -> bool:
    return _sentry_initialized and sentry_sdk is not None


def emit_json_error(
    *,
    request_id: str,
    method: str,
    path: str,
    exc: BaseException,
    status_code: int = 500,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Emit a single-line structured JSON error log record to stderr."""
    record: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "level": "ERROR",
        "event": "unhandled_exception",
        "environment": _config.ENVIRONMENT or "development",
        "request_id": request_id,
        "method": method,
        "path": path,
        "status_code": int(status_code),
        "error_type": type(exc).__name__,
        "message": str(exc)[:300],
    }
    if extra:
        record.update(extra)
    try:
        sys.stderr.write(json.dumps(record, ensure_ascii=False) + "\n")
        sys.stderr.flush()
    except Exception:
        pass
    return record


def capture_exception(exc: BaseException, *, request_id: str = "") -> None:
    """Forward exception to Sentry with request_id tag when Sentry is enabled."""
    if not is_sentry_active():
        return
    try:
        with sentry_sdk.push_scope() as scope:  # type: ignore[union-attr]
            if request_id:
                scope.set_tag("request_id", request_id)
            sentry_sdk.capture_exception(exc)  # type: ignore[union-attr]
    except Exception:
        pass


def emit_client_error(payload: dict[str, Any], *, request_id: str = "") -> dict[str, Any]:
    """Emit a sanitized structured JSON log record for a frontend error report."""
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "level": "ERROR",
        "event": "client_error",
        "environment": _config.ENVIRONMENT or "development",
        "request_id": request_id,
        "error_type": str(payload.get("name") or "Error")[:80],
        "message": str(payload.get("message") or "")[:400],
        "source": str(payload.get("source") or "")[:200],
        "line": int(payload.get("line") or 0),
    }
    try:
        sys.stderr.write(json.dumps(record, ensure_ascii=False) + "\n")
        sys.stderr.flush()
    except Exception:
        pass
    if is_sentry_active():
        try:
            with sentry_sdk.push_scope() as scope:  # type: ignore[union-attr]
                scope.set_tag("origin", "frontend")
                if request_id:
                    scope.set_tag("request_id", request_id)
                scope.set_extra("source", record["source"])
                scope.set_extra("line", record["line"])
                sentry_sdk.capture_message(f"[frontend] {record['error_type']}: {record['message']}", level="error")  # type: ignore[union-attr]
        except Exception:
            pass
    return record
