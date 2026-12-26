"""Tests for performance upgrades: CDN/static caching, gzip/ETag/304, Cloudinary transforms,
database hot indexes, frontend lazy code splitting, and SQLite/pool connection reuse.
"""

from pathlib import Path
import re

from fastapi.testclient import TestClient
import pytest

from app import db, filetransfer, main as main_mod

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _isolated_perf_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_URL", "")
    monkeypatch.setattr(db, "TURSO_DATABASE_URL", "")
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test_perf.db"))
    db.init_db()
    yield
    db.close_connections()


def test_versioned_html_static_cache_etag_304_and_gzip():
    c = TestClient(main_mod.app)

    # HTML serves cache-busted ?v=<8-hex> asset links with ETag & revalidation policy
    r_html = c.get("/", headers={"Accept-Encoding": "gzip"})
    assert r_html.status_code == 200
    assert r_html.headers.get("cache-control") == "no-cache, must-revalidate"
    html_etag = r_html.headers.get("etag")
    assert html_etag and html_etag.startswith('W/"')
    assert "vary" in r_html.headers and "accept-encoding" in r_html.headers["vary"].lower()
    m = re.search(r'/static/js/shell\.js\?v=([0-9a-f]{8})', r_html.text)
    assert m, "Expected versioned shell.js?v=<hash> in HTML"
    shell_ver = m.group(1)

    # Matching If-None-Match returns 304 Not Modified
    r_html_304 = c.get("/", headers={"If-None-Match": html_etag})
    assert r_html_304.status_code == 304

    # Versioned static asset gets immutable 1-year Cache-Control + ETag + gzip
    r_js = c.get(f"/static/js/shell.js?v={shell_ver}", headers={"Accept-Encoding": "gzip"})
    assert r_js.status_code == 200
    assert r_js.headers.get("cache-control") == "public, max-age=31536000, immutable"
    assert r_js.headers.get("content-encoding") == "gzip"
    js_etag = r_js.headers.get("etag")
    assert js_etag and js_etag.startswith('W/"')

    r_js_304 = c.get(f"/static/js/shell.js?v={shell_ver}", headers={"If-None-Match": js_etag})
    assert r_js_304.status_code == 304

    # Unversioned asset gets short public cache + stale-while-revalidate
    r_unver = c.get("/static/js/shell.js")
    assert r_unver.status_code == 200
    assert r_unver.headers.get("cache-control") == "public, max-age=3600, stale-while-revalidate=86400"

    # Health endpoint remains minimal 200 OK
    rh = c.get("/health")
    assert rh.status_code == 200
    assert rh.json() == {"status": "ok"}


def test_cloudinary_f_auto_q_auto_transforms_are_idempotent():
    img = "https://res.cloudinary.com/demo/image/upload/v123/chat/photo.jpg"
    transformed = filetransfer.apply_cloudinary_transforms(img, kind="image")
    assert transformed == "https://res.cloudinary.com/demo/image/upload/f_auto,q_auto/v123/chat/photo.jpg"
    # Idempotent: calling twice does not double-insert
    assert filetransfer.apply_cloudinary_transforms(transformed, kind="image") == transformed

    vid = "https://res.cloudinary.com/demo/video/upload/clip.mp4?foo=bar"
    assert (
        filetransfer.apply_cloudinary_transforms(vid, kind="video")
        == "https://res.cloudinary.com/demo/video/upload/f_auto,q_auto/clip.mp4?foo=bar"
    )

    # Raw & non-Cloudinary URLs are untouched
    raw = "https://res.cloudinary.com/demo/raw/upload/doc.pdf"
    assert filetransfer.apply_cloudinary_transforms(raw, kind="image") == raw
    supa = "https://xyz.supabase.co/storage/v1/object/sign/bucket/a.png?token=1"
    assert filetransfer.apply_cloudinary_transforms(supa, kind="image") == supa


def test_hot_database_indexes_created_in_init_db():
    rows = db._run_query("SELECT name FROM sqlite_master WHERE type = 'index'", fetch="all")
    names = {r["name"] for r in rows}
    expected = {
        "idx_messages_conv_id",
        "idx_messages_conv_ts",
        "idx_messages_sender_id",
        "idx_messages_pinned",
        "idx_messages_expires",
        "idx_messages_vanish",
        "idx_conv_members_user_conv",
        "idx_conv_members_user_req",
        "idx_msg_receipts_user",
        "idx_reactions_user",
        "idx_message_edits_msg",
        "idx_message_hidden_msg",
        "idx_users_display_name",
        "idx_contacts_contact_uid",
        "idx_relationships_user",
        "idx_relationships_target",
        "idx_blocks_blocked",
        "idx_restricted_target",
        "idx_user_reports_status",
        "idx_user_reports_reporter",
        "idx_files_uploader_created",
        "idx_shared_album_items_att",
        "idx_poll_votes_user",
        "idx_calls_conv_started",
        "idx_calls_initiator_started",
        "idx_story_views_viewer",
        "idx_sessions_expires",
        "idx_user_devices_uid",
    }
    missing = expected - names
    assert not missing, f"Missing indexes: {sorted(missing)}"


def test_sqlite_singleton_connection_reuse_wal_swap_and_shutdown(tmp_path, monkeypatch):
    # First query opens & caches connection with WAL mode
    db._run_query("SELECT 1", fetch="one")
    conn1 = db._sqlite_conn
    assert conn1 is not None
    mode = db._run_query("PRAGMA journal_mode", fetch="one")
    assert str(next(iter(mode.values()))).lower() == "wal"

    # Subsequent queries reuse the exact same connection object
    db._run_query("SELECT 2", fetch="one")
    assert db._sqlite_conn is conn1

    # Changing DB_PATH cleanly closes old handle and swaps to a new connection
    other_db = str(tmp_path / "other_perf.db")
    monkeypatch.setattr(db, "DB_PATH", other_db)
    db.init_db()
    conn2 = db._sqlite_conn
    assert conn2 is not None and conn2 is not conn1

    # close_connections() resets singleton cleanly
    db.close_connections()
    assert db._sqlite_conn is None


def test_frontend_code_splitting_static_graph():
    index_html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert "vendor/qrcode.min.js" not in index_html
    assert "vendor/jsQR.min.js" not in index_html

    shell_js = (ROOT / "static" / "js" / "shell.js").read_text(encoding="utf-8")
    for mod in ("calling.js", "rich_media.js", "ephemeral_social.js", "privacy_sync.js"):
        assert f'from "/static/js/{mod}"' not in shell_js, f"{mod} must not be statically imported"
        assert f"import(`/static/js/{mod}" in shell_js, f"{mod} must be dynamically imported"

    att_js = (ROOT / "static" / "js" / "attachments.js").read_text(encoding="utf-8")
    assert 'from "/static/js/rich_media.js"' not in att_js
    assert 'from "/static/js/image_compress.js"' in att_js
