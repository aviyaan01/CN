"""Lightweight runtime feature flags backed by env vars and optional DB overrides.

Supports disabling gated endpoints with HTTP 503 and hiding UI features dynamically
without redeploying code.
"""

import os
import time
from typing import Any

from fastapi import HTTPException

from app import db

# flag_name -> (ENV_VAR, default_enabled)
FLAG_DEFS: dict[str, tuple[str, bool]] = {
    "calls": ("FEATURE_CALLS", True),
    "ai": ("FEATURE_AI", False),
    "gifs": ("FEATURE_GIFS", True),
    "stories": ("FEATURE_STORIES", True),
    "e2ee_backup": ("FEATURE_E2EE_BACKUP", True),
}

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}


def _env_flag_default(name: str) -> bool:
    env_key, default = FLAG_DEFS[name]
    raw = os.getenv(env_key, "").strip().lower()
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    return default


def _load_db_overrides() -> dict[str, bool]:
    """Read optional `flag:<name>` overrides from the existing `settings` table."""
    out: dict[str, bool] = {}
    try:
        rows = db._run_query(
            "SELECT key, value FROM settings WHERE key LIKE 'flag:%'",
            fetch="all",
        )
    except Exception:
        return out
    for row in rows or []:
        k = str(row.get("key") or "")
        name = k.removeprefix("flag:")
        if name in FLAG_DEFS:
            val = str(row.get("value") or "").strip().lower()
            if val in _TRUTHY:
                out[name] = True
            elif val in _FALSY:
                out[name] = False
    return out


def get_all_flags() -> dict[str, bool]:
    """Return effective boolean map for every known feature flag."""
    overrides = _load_db_overrides()
    return {
        name: overrides[name] if name in overrides else _env_flag_default(name)
        for name in FLAG_DEFS
    }


def is_flag_enabled(name: str) -> bool:
    """Return whether a single feature flag is currently enabled."""
    if name not in FLAG_DEFS:
        return False
    return bool(get_all_flags().get(name, False))


def set_flag_override(name: str, enabled: bool, updated_by: str = "admin") -> dict[str, Any]:
    """Persist a runtime DB override for `name` (takes effect immediately)."""
    if name not in FLAG_DEFS:
        raise ValueError(f"Unknown feature flag: {name}")
    key = f"flag:{name}"
    val = "1" if enabled else "0"
    now = int(time.time())
    db._run_query(
        """
        INSERT INTO settings (key, value, updated_by, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value = excluded.value,
            updated_by = excluded.updated_by,
            updated_at = excluded.updated_at
        """,
        (key, val, str(updated_by or "admin"), now),
    )
    return {"flag": name, "enabled": bool(enabled), "flags": get_all_flags()}


def clear_flag_override(name: str) -> dict[str, Any]:
    """Delete a DB override so the flag falls back to its env var / default."""
    if name not in FLAG_DEFS:
        raise ValueError(f"Unknown feature flag: {name}")
    db._run_query("DELETE FROM settings WHERE key = ?", (f"flag:{name}",))
    return {"flag": name, "enabled": is_flag_enabled(name), "flags": get_all_flags()}


def require_flag(name: str):
    """FastAPI dependency returning HTTP 503 when feature flag `name` is disabled."""
    def _dep() -> None:
        if not is_flag_enabled(name):
            raise HTTPException(
                status_code=503,
                detail=f"Feature '{name}' is currently disabled.",
            )
    return _dep
