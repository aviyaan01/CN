"""Tests for UI/UX polish: anti-flash theme bootstrap, unified toast API,
inline form validation helpers, dark/light contrast tokens, and 5s Undo hooks.
"""

from pathlib import Path

from fastapi.testclient import TestClient

from app import main as main_mod

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"


def test_theme_init_script_served_and_loaded_before_stylesheets():
    c = TestClient(main_mod.app)
    r = c.get("/static/theme-init.js")
    assert r.status_code == 200
    assert "prefers-color-scheme" in r.text
    assert "netchat_theme" in r.text
    assert "colorScheme" in r.text
    assert "etag" in r.headers

    html_pages = [
        "index.html",
        "admin.html",
        "dashboard.html",
        "lifecycle.html",
        "architecture.html",
        "network-lab.html",
    ]
    for page in html_pages:
        txt = (STATIC / page).read_text(encoding="utf-8")
        init_pos = txt.find('src="/static/theme-init.js"')
        css_pos = txt.find('href="/static/css/theme.css"')
        assert init_pos != -1, f"Missing theme-init.js in {page}"
        assert css_pos != -1 and init_pos < css_pos, f"theme-init.js must load before theme.css in {page}"


def test_dark_light_contrast_and_toast_error_tokens():
    theme_css = (STATIC / "css" / "theme.css").read_text(encoding="utf-8")
    assert "color-scheme: dark;" in theme_css
    assert "color-scheme: light;" in theme_css

    tokens_css = (STATIC / "css" / "messenger-tokens.css").read_text(encoding="utf-8")
    assert "color-scheme: dark;" in tokens_css
    assert "color-scheme: light;" in tokens_css

    comp_css = (STATIC / "css" / "components.css").read_text(encoding="utf-8")
    for cls in (".toast-warning", ".toast-action", ".toast-close", ".toast-progress", ".is-invalid", ".field-error"):
        assert cls in comp_css, f"Missing {cls} in components.css"
    assert '[data-theme="light"] .skeleton' in comp_css
    assert '[data-theme="light"] .step-socket' in comp_css


def test_unified_toast_inline_errors_and_undo_hooks():
    ui_js = (STATIC / "js" / "ui.js").read_text(encoding="utf-8")
    for sym in (
        "export function showToast(",
        "export function toast(",
        "export function setFieldError(",
        "export function clearFieldError(",
        "export function clearFormErrors(",
        "export function bindClearErrorsOnInput(",
    ):
        assert sym in ui_js, f"Missing {sym} in ui.js"
    # initTheme must not force-write localStorage when following OS preference
    assert 'applyTheme(hasSaved ? saved : (sysLight ? "light" : "dark"), false);' in ui_js

    shell_js = (STATIC / "js" / "shell.js").read_text(encoding="utf-8")
    for needle in (
        'bindClearErrorsOnInput(loginFormEl)',
        'bindClearErrorsOnInput(signupFormEl)',
        'bindClearErrorsOnInput(profFormEl)',
        'setFieldError(cgNameEl',
        'actionLabel: "Undo"',
        'Chat archived',
        'Message removed for you',
        'Message unpinned',
        'Draft cleared',
    ):
        assert needle in shell_js, f"Missing {needle!r} in shell.js"

    priv_js = (STATIC / "js" / "privacy_sync.js").read_text(encoding="utf-8")
    assert "bindClearErrorsOnInput(alUnlockForm)" in priv_js
    assert "bindClearErrorsOnInput(alSettingsForm)" in priv_js

    eph_js = (STATIC / "js" / "ephemeral_social.js").read_text(encoding="utf-8")
    assert '"Note cleared"' in eph_js and 'actionLabel: "Undo"' in eph_js
