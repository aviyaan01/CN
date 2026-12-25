"""Pytest configuration: ensure required env vars and isolated temp DB."""

import os
import tempfile
from pathlib import Path

os.environ.setdefault("ADMIN_PASSWORD", "test-secret")
os.environ["TURSO_DATABASE_URL"] = ""
os.environ["TURSO_AUTH_TOKEN"] = ""
os.environ["DATABASE_URL"] = "sqlite"
_TMP_DIR = Path(tempfile.mkdtemp(prefix="netchat_pytest_"))
os.environ["DB_PATH"] = str(_TMP_DIR / "test_netchat.db")
os.environ["KEYS_DIR"] = str(_TMP_DIR / "keys")
