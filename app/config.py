"""Configuration loader for NetChat.

Reads settings from a .env file (if present) and environment variables,
exposing typed constants for the rest of the application.
"""

import os
from dotenv import load_dotenv

# Load variables from .env in the project root into os.environ
load_dotenv()


def _get_int(name: str, default: int) -> int:
    """Read an integer environment variable with a fallback default."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got {raw!r}") from exc


def _get_bool(name: str, default: bool) -> bool:
    """Read a boolean environment variable with a fallback default."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# Network binding and socket settings
HOST: str = os.getenv("HOST", "0.0.0.0")
# Cloud platforms often inject PORT; if present, it overrides WEB_PORT
WEB_PORT: int = _get_int("PORT", _get_int("WEB_PORT", 8000))
TCP_PORT: int = _get_int("TCP_PORT", 55555)
BACKLOG: int = _get_int("BACKLOG", 5)
ENABLE_TCP_SERVER: bool = _get_bool("ENABLE_TCP_SERVER", True)
ENABLE_NETWORK_TOOLS: bool = _get_bool("ENABLE_NETWORK_TOOLS", True)
ENABLE_LAB: bool = _get_bool("ENABLE_LAB", True)

# Admin & optional moderator authentication secrets (never hardcode a fallback)
ADMIN_PASSWORD: str = os.getenv("ADMIN_PASSWORD", "").strip()
if not ADMIN_PASSWORD:
    raise RuntimeError(
        "ADMIN_PASSWORD is missing. Copy .env.example to .env and set ADMIN_PASSWORD."
    )
MOD_PASSWORD: str = os.getenv("MOD_PASSWORD", "").strip()
ADMIN_USERNAME: str = os.getenv("ADMIN_USERNAME", "").strip()
ADMIN_BOOTSTRAP: bool = _get_bool("ADMIN_BOOTSTRAP", False)

# Application limits and heartbeat timings (seconds)
MAX_MESSAGE_LENGTH: int = _get_int("MAX_MESSAGE_LENGTH", 500)
MAX_UPLOAD_MB: int = _get_int("MAX_UPLOAD_MB", 100)
# Keep default 10 MB when MAX_FILE_SIZE_MB is unset (preserves legacy test expectations);
# production deployments can set MAX_UPLOAD_MB=100 or MAX_FILE_SIZE_MB=100.
_has_explicit_max_file = os.getenv("MAX_FILE_SIZE_MB", "").strip() != ""
_has_explicit_max_upload = os.getenv("MAX_UPLOAD_MB", "").strip() != ""
MAX_FILE_SIZE_MB: int = (
    _get_int("MAX_FILE_SIZE_MB", 10)
    if _has_explicit_max_file
    else (_get_int("MAX_UPLOAD_MB", 100) if _has_explicit_max_upload else 10)
)
HEARTBEAT_INTERVAL: int = _get_int("HEARTBEAT_INTERVAL", 10)
HEARTBEAT_TIMEOUT: int = _get_int("HEARTBEAT_TIMEOUT", 30)
RATE_LIMIT_PER_SEC: int = _get_int("RATE_LIMIT_PER_SEC", 5)
RATE_BURST: int = _get_int("RATE_BURST", 10)
FILE_CHUNK_SIZE: int = _get_int("FILE_CHUNK_SIZE", 8192)
FILE_URL_TTL_SECONDS: int = _get_int("FILE_URL_TTL_SECONDS", 60)
REQUIRE_E2EE_FOR_DM: bool = _get_bool("REQUIRE_E2EE_FOR_DM", True)

# Optional external GIF search providers (falls back cleanly to curated built-in GIFs when unset)
GIPHY_API_KEY: str = os.getenv("GIPHY_API_KEY", "").strip()
TENOR_API_KEY: str = os.getenv("TENOR_API_KEY", "").strip()

# WebRTC ICE / STUN / TURN configuration (optional ICE_SERVERS_JSON for Coturn/TURN credentials)
ICE_SERVERS_JSON: str = os.getenv("ICE_SERVERS_JSON", "").strip()
CALL_RING_TIMEOUT_SECONDS: int = _get_int("CALL_RING_TIMEOUT_SECONDS", 45)
# Optional future SFU scaling hooks (LiveKit)
LIVEKIT_URL: str = os.getenv("LIVEKIT_URL", "").strip()
LIVEKIT_API_KEY: str = os.getenv("LIVEKIT_API_KEY", "").strip()


def get_ice_servers() -> list[dict]:
    """Return parsed ICE_SERVERS_JSON list or sensible public Google STUN defaults."""
    import json as _json

    raw = os.getenv("ICE_SERVERS_JSON", ICE_SERVERS_JSON).strip()
    if raw:
        try:
            parsed = _json.loads(raw)
            if isinstance(parsed, list) and parsed:
                return [x for x in parsed if isinstance(x, dict) and x.get("urls")]
        except Exception:
            pass
    return [
        {"urls": "stun:stun.l.google.com:19302"},
        {"urls": "stun:stun1.l.google.com:19302"},
    ]

# SQLite database path, optional Turso / Postgres URLs, and RSA key config
DB_PATH: str = os.getenv("DB_PATH", "netchat.db")
TURSO_DATABASE_URL: str = os.getenv("TURSO_DATABASE_URL", "").strip()
TURSO_AUTH_TOKEN: str = os.getenv("TURSO_AUTH_TOKEN", "").strip()
DATABASE_URL: str = os.getenv("DATABASE_URL", "").strip()
KEYS_DIR: str = os.getenv("KEYS_DIR", "keys")
SERVER_RSA_PRIVATE_KEY: str = os.getenv("SERVER_RSA_PRIVATE_KEY", "").strip()

# Optional Supabase Storage for persistent file uploads (falls back to uploads/ locally)
SUPABASE_URL: str = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY: str = os.getenv("SUPABASE_KEY", "").strip()
SUPABASE_STORAGE_BUCKET: str = (
    os.getenv("SUPABASE_STORAGE_BUCKET", "netchat-uploads").strip() or "netchat-uploads"
)

# Optional Cloudinary CDN configuration (for f_auto,q_auto media delivery transforms)
CLOUDINARY_CLOUD_NAME: str = os.getenv("CLOUDINARY_CLOUD_NAME", "").strip()
CLOUDINARY_API_KEY: str = os.getenv("CLOUDINARY_API_KEY", "").strip()
CLOUDINARY_API_SECRET: str = os.getenv("CLOUDINARY_API_SECRET", "").strip()

# Shared secret for verifying incoming external webhooks (HMAC-SHA256 + timestamp replay protection)
WEBHOOK_SECRET: str = os.getenv("WEBHOOK_SECRET", "").strip()

# Observability & Sentry error tracking (disabled locally when SENTRY_DSN is empty)
ENVIRONMENT: str = os.getenv("ENVIRONMENT", "development").strip() or "development"
SENTRY_DSN: str = os.getenv("SENTRY_DSN", "").strip()
try:
    SENTRY_TRACES_SAMPLE_RATE: float = max(0.0, min(1.0, float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.1") or "0.1")))
except ValueError:
    SENTRY_TRACES_SAMPLE_RATE = 0.1

# Feature flag defaults (overridable at runtime via admin API / DB settings table)
FEATURE_CALLS: bool = _get_bool("FEATURE_CALLS", True)
FEATURE_AI: bool = _get_bool("FEATURE_AI", False)
FEATURE_GIFS: bool = _get_bool("FEATURE_GIFS", True)
FEATURE_STORIES: bool = _get_bool("FEATURE_STORIES", True)
FEATURE_E2EE_BACKUP: bool = _get_bool("FEATURE_E2EE_BACKUP", True)

# Comma-separated frontend origins for CORS & WebSocket checks (empty = same origin only)
FRONTEND_ORIGINS: list[str] = [
    o.strip().rstrip("/")
    for o in os.getenv("FRONTEND_ORIGINS", "").split(",")
    if o.strip()
]
