/**
 * Step 8: Privacy, Security & Multi-Device Controller
 * - E2EE Zero-Knowledge Encrypted Secret Backup (PIN or 24-char Recovery Key via PBKDF2-SHA-256 >= 150k + AES-GCM-256)
 * - App Lock (salted server-verified PIN + idle timeout + optional WebAuthn Biometrics)
 * - Multi-Device Registry ("Linked Devices") + device:revoked handling
 * - Unified Full-Text Search dropdown with safe DOM <mark> highlighting (zero innerHTML)
 */

import { b64ToBytes, bytesToB64, hasWebCrypto } from "/static/js/e2ee.js";
import { keystore } from "/static/js/keystore.js";
import { bindClearErrorsOnInput, clearFieldError, clearFormErrors, setFieldError } from "/static/js/ui.js";

const DEVICE_ID_STORAGE_KEY = "netchat_device_id";
const BACKUP_KDF_ITERATIONS = 150000;
const utf8Enc = new TextEncoder();
const utf8Dec = new TextDecoder();

function generateRecoveryKey24() {
  const alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789";
  const bytes = new Uint8Array(24);
  crypto.getRandomValues(bytes);
  const chars = Array.from(bytes, (b) => alphabet[b % alphabet.length]).join("");
  return chars.match(/.{1,4}/g).join("-");
}

async function deriveAesKeyFromSecret(secret, saltBytes, iterations = BACKUP_KDF_ITERATIONS) {
  const base = await crypto.subtle.importKey("raw", utf8Enc.encode(String(secret)), "PBKDF2", false, ["deriveKey"]);
  return crypto.subtle.deriveKey(
    { name: "PBKDF2", hash: "SHA-256", salt: saltBytes, iterations },
    base,
    { name: "AES-GCM", length: 256 },
    false,
    ["encrypt", "decrypt"]
  );
}

function appendHighlightedText(parentEl, fullText, query) {
  const text = String(fullText || "");
  const q = String(query || "").trim();
  if (!q) { parentEl.textContent = text; return; }
  const lowText = text.toLowerCase();
  const lowQ = q.toLowerCase();
  let pos = 0;
  let idx = lowText.indexOf(lowQ, pos);
  if (idx === -1) { parentEl.textContent = text; return; }
  while (idx !== -1) {
    if (idx > pos) parentEl.appendChild(document.createTextNode(text.slice(pos, idx)));
    const mark = document.createElement("mark");
    mark.textContent = text.slice(idx, idx + q.length);
    parentEl.appendChild(mark);
    pos = idx + q.length;
    idx = lowText.indexOf(lowQ, pos);
  }
  if (pos < text.length) parentEl.appendChild(document.createTextNode(text.slice(pos)));
}

export function createPrivacySyncController(deps) {
  const {
    apiFetch,
    toast,
    getCurrentUser,
    getE2ee,
    applyAvatarEl,
    openConversation,
    refreshConversations,
    onForceLogout,
  } = deps;

  let currentDeviceId = (() => {
    const raw = localStorage.getItem(DEVICE_ID_STORAGE_KEY);
    return raw && /^\d+$/.test(raw) ? Number(raw) : null;
  })();
  let appLockEnabled = false;
  let appLockTimeoutSec = 0;
  let idleTimerId = null;
  let webAuthnSupported = false;
  let searchTimer = null;

  function detectPlatform() {
    const ua = navigator.userAgent || "";
    if (/Android/i.test(ua)) return "android";
    if (/iPhone|iPad|iPod/i.test(ua)) return "ios";
    if (/Electron/i.test(ua)) return "desktop";
    return "web";
  }

  function detectDeviceName() {
    const ua = navigator.userAgent || "";
    const browser = /Edg/i.test(ua) ? "Edge" : /Chrome/i.test(ua) ? "Chrome" : /Firefox/i.test(ua) ? "Firefox" : /Safari/i.test(ua) ? "Safari" : "Browser";
    const os = /Windows/i.test(ua) ? "Windows" : /Mac/i.test(ua) ? "macOS" : /Linux/i.test(ua) ? "Linux" : /Android/i.test(ua) ? "Android" : /iPhone|iPad/i.test(ua) ? "iOS" : "Device";
    return `${browser} on ${os}`;
  }

  // --- Multi-Device Registration & Management ---
  async function registerCurrentDevice() {
    try {
      const idObj = getE2ee?.()?.getIdentity?.();
      const r = await apiFetch("/v1/devices/register", {
        method: "POST",
        body: JSON.stringify({
          platform: detectPlatform(),
          device_name: detectDeviceName(),
          identity_pub_key: idObj?.publicKeyB64 || null,
          device_id: currentDeviceId,
        }),
      });
      if (r.ok) {
        const d = await r.json();
        currentDeviceId = Number(d.device_id);
        localStorage.setItem(DEVICE_ID_STORAGE_KEY, String(currentDeviceId));
      }
    } catch {}
    return currentDeviceId;
  }

  async function refreshDevicesPanel() {
    const wrap = document.getElementById("linked-devices-list");
    if (!wrap) return;
    wrap.replaceChildren();
    try {
      const q = currentDeviceId ? `?current_device_id=${currentDeviceId}` : "";
      const r = await apiFetch(`/v1/devices${q}`);
      if (!r.ok) return;
      const devices = await r.json();
      if (!devices.length) {
        const e = document.createElement("div");
        e.className = "muted";
        e.style.fontSize = "12px";
        e.textContent = "No linked devices yet.";
        wrap.appendChild(e);
        return;
      }
      for (const dev of devices) {
        const row = document.createElement("div");
        row.className = "device-row";
        const info = document.createElement("div");
        info.style.minWidth = "0";
        const top = document.createElement("div");
        top.style.cssText = "display:flex;align-items:center;gap:6px;flex-wrap:wrap;";
        const nm = document.createElement("strong");
        nm.style.fontSize = "13px";
        nm.textContent = dev.device_name || dev.platform;
        top.appendChild(nm);
        if (dev.is_current) {
          const b = document.createElement("span");
          b.className = "device-badge-current";
          b.textContent = "Current";
          top.appendChild(b);
        }
        const sub = document.createElement("div");
        sub.className = "muted";
        sub.style.fontSize = "11px";
        sub.textContent = `${dev.platform} · Last active ${new Date(dev.last_active_at * 1000).toLocaleString()}`;
        info.append(top, sub);

        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn btn-danger";
        btn.textContent = "Log out";
        btn.onclick = async () => {
          const dr = await apiFetch(`/v1/devices/${dev.device_id}`, { method: "DELETE" });
          if (dr.ok) {
            toast("Device logged out", "info");
            if (dev.is_current) onForceLogout("This device was revoked.");
            else refreshDevicesPanel();
          }
        };
        row.append(info, btn);
        wrap.appendChild(row);
      }
    } catch {}
  }

  // --- E2EE Zero-Knowledge Encrypted Secret Backup & Restore ---
  async function refreshBackupStatus() {
    const statusEl = document.getElementById("sec-backup-status");
    const delBtn = document.getElementById("sec-backup-delete-btn");
    if (!statusEl) return;
    try {
      const r = await apiFetch("/v1/e2ee/backup");
      if (r.status === 404) {
        statusEl.textContent = "No backup saved yet.";
        if (delBtn) delBtn.hidden = true;
        return;
      }
      if (r.ok) {
        const d = await r.json();
        statusEl.textContent = `Protected (${d.backup_type === "recovery_key" ? "Recovery Key" : "PIN"}) · Updated ${new Date(d.updated_at * 1000).toLocaleDateString()}`;
        if (delBtn) delBtn.hidden = false;
      }
    } catch {}
  }

  async function createEncryptedBackup(secret, backupType) {
    if (!hasWebCrypto()) {
      toast("WebCrypto unavailable (requires HTTPS or localhost).", "error");
      return false;
    }
    const me = getCurrentUser();
    const idObj = getE2ee?.()?.getIdentity?.();
    if (!me || !idObj) {
      toast("E2EE identity key not ready yet.", "warning");
      return false;
    }
    const cleanSecret = String(secret || "").trim();
    if (cleanSecret.length < 6) {
      toast("Backup secret must be at least 6 characters.", "warning");
      return false;
    }
    const payload = JSON.stringify({
      userId: me.id,
      keyId: idObj.keyId,
      publicKeyB64: idObj.publicKeyB64,
      createdAt: idObj.createdAt || Date.now(),
      note: "NetChat client-side encrypted E2EE metadata backup",
    });
    const salt = crypto.getRandomValues(new Uint8Array(16));
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const aesKey = await deriveAesKeyFromSecret(cleanSecret, salt, BACKUP_KDF_ITERATIONS);
    const ct = new Uint8Array(await crypto.subtle.encrypt({ name: "AES-GCM", iv }, aesKey, utf8Enc.encode(payload)));

    const r = await apiFetch("/v1/e2ee/backup", {
      method: "PUT",
      body: JSON.stringify({
        backup_version: 1,
        kdf_salt_b64: bytesToB64(salt),
        kdf_iterations: BACKUP_KDF_ITERATIONS,
        iv_b64: bytesToB64(iv),
        ciphertext_b64: bytesToB64(ct),
        key_fingerprint: idObj.keyId || "",
        backup_type: backupType,
      }),
    });
    if (r.ok) {
      toast("Encrypted secret backup saved (zero-knowledge).", "success");
      await refreshBackupStatus();
      return true;
    }
    const err = await r.json().catch(() => ({}));
    toast(err.detail || "Failed to save backup", "error");
    return false;
  }

  async function restoreEncryptedBackup(secret) {
    if (!hasWebCrypto()) {
      toast("WebCrypto unavailable.", "error");
      return false;
    }
    const r = await apiFetch("/v1/e2ee/backup");
    if (!r.ok) {
      toast("No encrypted backup found.", "warning");
      return false;
    }
    const bk = await r.json();
    try {
      const salt = b64ToBytes(bk.kdf_salt_b64);
      const iv = b64ToBytes(bk.iv_b64);
      const ct = b64ToBytes(bk.ciphertext_b64);
      const aesKey = await deriveAesKeyFromSecret(String(secret || "").trim(), salt, Number(bk.kdf_iterations || BACKUP_KDF_ITERATIONS));
      const plainBytes = new Uint8Array(await crypto.subtle.decrypt({ name: "AES-GCM", iv }, aesKey, ct));
      const parsed = JSON.parse(utf8Dec.decode(plainBytes));
      if (parsed && parsed.keyId) {
        const me = getCurrentUser();
        if (me) {
          const existing = await keystore.getIdentity(me.id);
          if (!existing && parsed.publicKeyB64) {
            toast(`Verified backup fingerprint ${parsed.keyId}. Unlock identity key backup to restore private key.`, "info");
          } else {
            toast(`Backup verified & decrypted locally (key ${parsed.keyId})!`, "success");
          }
        }
        return true;
      }
      return false;
    } catch {
      toast("Incorrect PIN or Recovery Key — decryption failed.", "error");
      return false;
    }
  }

  // --- App Lock (PIN + Idle Timeout + Optional WebAuthn Biometrics) ---
  function resetIdleTimer() {
    if (idleTimerId) { clearTimeout(idleTimerId); idleTimerId = null; }
    if (!appLockEnabled || !appLockTimeoutSec) return;
    idleTimerId = setTimeout(() => lockApp(), appLockTimeoutSec * 1000);
  }

  function lockApp() {
    if (!appLockEnabled) return;
    const ov = document.getElementById("app-lock-overlay");
    const inp = document.getElementById("app-lock-pin-input");
    const err = document.getElementById("app-lock-err");
    if (ov) ov.hidden = false;
    if (err) err.hidden = true;
    if (inp) { inp.value = ""; inp.focus(); }
  }

  function unlockAppUi() {
    const ov = document.getElementById("app-lock-overlay");
    if (ov) ov.hidden = true;
    resetIdleTimer();
  }

  async function refreshAppLockStatus(lockOnLoad = false) {
    try {
      const r = await apiFetch("/v1/security/app-lock");
      if (!r.ok) return;
      const d = await r.json();
      appLockEnabled = Boolean(d.enabled);
      appLockTimeoutSec = Number(d.timeout_sec || 0);
      const stEl = document.getElementById("al-status-label");
      const lockMenuBtn = document.getElementById("menu-lock-now-btn");
      const chkEl = document.getElementById("al-enable-chk");
      const selEl = document.getElementById("al-timeout-select");
      if (stEl) stEl.textContent = appLockEnabled ? `Enabled (timeout: ${appLockTimeoutSec || "manual"}s)` : "Disabled";
      if (lockMenuBtn) lockMenuBtn.hidden = !appLockEnabled;
      if (chkEl) chkEl.checked = appLockEnabled;
      if (selEl && appLockEnabled) selEl.value = String(appLockTimeoutSec);
      const bioBtn = document.getElementById("app-lock-bio-btn");
      if (bioBtn) bioBtn.hidden = !webAuthnSupported;
      if (appLockEnabled && lockOnLoad) lockApp();
      else resetIdleTimer();
    } catch {}
  }

  function onLogout() {
    appLockEnabled = false;
    appLockTimeoutSec = 0;
    if (idleTimerId) { clearTimeout(idleTimerId); idleTimerId = null; }
    if (searchTimer) { clearTimeout(searchTimer); searchTimer = null; }
    const ov = document.getElementById("app-lock-overlay");
    if (ov) ov.hidden = true;
    const drop = document.getElementById("unified-search-dropdown");
    if (drop) { drop.hidden = true; drop.replaceChildren(); }
  }

  async function tryBiometricUnlock() {
    if (!window.PublicKeyCredential) return;
    try {
      const challenge = crypto.getRandomValues(new Uint8Array(32));
      await navigator.credentials.get({
        publicKey: { challenge, timeout: 15000, userVerification: "required" },
      });
      unlockAppUi();
      toast("Unlocked with biometrics", "success");
    } catch {
      toast("Biometric unlock unavailable — please enter your PIN.", "info");
    }
  }

  // --- Unified Full-Text Search Dropdown ---
  function initUnifiedSearch() {
    const inp = document.getElementById("chat-list-search");
    const drop = document.getElementById("unified-search-dropdown");
    if (!inp || !drop) return;

    const hideDrop = () => { drop.hidden = true; drop.replaceChildren(); };

    inp.addEventListener("input", () => {
      const q = inp.value.trim();
      if (searchTimer) clearTimeout(searchTimer);
      if (q.length < 2) { hideDrop(); return; }
      searchTimer = setTimeout(async () => {
        try {
          const r = await apiFetch(`/v1/search?q=${encodeURIComponent(q)}&scope=all&limit=15`);
          if (!r.ok || inp.value.trim() !== q) return;
          const data = await r.json();
          drop.replaceChildren();
          const hasAny =
            (data.contacts?.length || 0) + (data.conversations?.length || 0) + (data.messages?.length || 0) > 0;
          if (!hasAny) {
            const none = document.createElement("div");
            none.className = "muted";
            none.style.cssText = "font-size:12px;padding:8px;";
            none.textContent = "No matching contacts, chats, or messages.";
            drop.appendChild(none);
            drop.hidden = false;
            return;
          }
          if (data.contacts?.length) {
            const lbl = document.createElement("div"); lbl.className = "us-group-label"; lbl.textContent = "Contacts";
            drop.appendChild(lbl);
            for (const u of data.contacts) {
              const btn = document.createElement("button");
              btn.type = "button"; btn.className = "us-result-item";
              const av = document.createElement("span"); av.className = "avatar-circle sm"; applyAvatarEl(av, u);
              const tx = document.createElement("div"); tx.className = "us-result-text";
              const ti = document.createElement("div"); ti.className = "us-result-title"; appendHighlightedText(ti, u.display_name, q);
              const sn = document.createElement("div"); sn.className = "us-result-snippet"; appendHighlightedText(sn, `@${u.username}`, q);
              tx.append(ti, sn);
              btn.append(av, tx);
              btn.onclick = async () => {
                hideDrop();
                const dr = await apiFetch("/v1/conversations", { method: "POST", body: JSON.stringify({ type: "direct", user_id: u.id }) });
                if (dr.ok) { const dm = await dr.json(); await refreshConversations(); openConversation(dm.id); }
              };
              drop.appendChild(btn);
            }
          }
          if (data.conversations?.length) {
            const lbl = document.createElement("div"); lbl.className = "us-group-label"; lbl.textContent = "Conversations";
            drop.appendChild(lbl);
            for (const cv of data.conversations) {
              const btn = document.createElement("button");
              btn.type = "button"; btn.className = "us-result-item";
              const av = document.createElement("span"); av.className = "avatar-circle sm"; applyAvatarEl(av, cv);
              const tx = document.createElement("div"); tx.className = "us-result-text";
              const ti = document.createElement("div"); ti.className = "us-result-title"; appendHighlightedText(ti, cv.title, q);
              tx.appendChild(ti);
              btn.append(av, tx);
              btn.onclick = () => { hideDrop(); openConversation(cv.id); };
              drop.appendChild(btn);
            }
          }
          if (data.messages?.length) {
            const lbl = document.createElement("div"); lbl.className = "us-group-label"; lbl.textContent = "Messages";
            drop.appendChild(lbl);
            for (const m of data.messages) {
              const btn = document.createElement("button");
              btn.type = "button"; btn.className = "us-result-item";
              const tx = document.createElement("div"); tx.className = "us-result-text";
              const ti = document.createElement("div"); ti.className = "us-result-title";
              ti.textContent = `${m.sender_name} · ${m.conv_name}`;
              const sn = document.createElement("div"); sn.className = "us-result-snippet";
              appendHighlightedText(sn, m.text, q);
              tx.append(ti, sn);
              btn.appendChild(tx);
              btn.onclick = async () => {
                hideDrop();
                await openConversation(m.conversation_id);
                setTimeout(() => {
                  const target = document.querySelector(`[data-msg-id="${m.id}"]`);
                  if (target) {
                    target.scrollIntoView({ behavior: "smooth", block: "center" });
                    target.classList.add("msg-highlight");
                    setTimeout(() => target.classList.remove("msg-highlight"), 1600);
                  }
                }, 260);
              };
              drop.appendChild(btn);
            }
          }
          drop.hidden = false;
        } catch {}
      }, 250);
    });

    document.addEventListener("click", (e) => {
      if (!drop.hidden && !drop.contains(e.target) && e.target !== inp) hideDrop();
    });
  }

  function initUi() {
    if (window.PublicKeyCredential && typeof PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable === "function") {
      PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable()
        .then((ok) => { webAuthnSupported = Boolean(ok); })
        .catch(() => { webAuthnSupported = false; });
    }

    initUnifiedSearch();

    // Idle activity listeners for App Lock
    ["pointerdown", "keydown", "scroll"].forEach((evName) => {
      window.addEventListener(evName, () => resetIdleTimer(), { passive: true });
    });
    document.getElementById("menu-lock-now-btn")?.addEventListener("click", () => {
      document.getElementById("rail-avatar-menu").hidden = true;
      lockApp();
    });
    document.getElementById("app-lock-bio-btn")?.addEventListener("click", tryBiometricUnlock);
    const alUnlockForm = document.getElementById("app-lock-form");
    bindClearErrorsOnInput(alUnlockForm);
    alUnlockForm?.addEventListener("submit", async (e) => {
      e.preventDefault();
      clearFormErrors(alUnlockForm);
      const inp = document.getElementById("app-lock-pin-input");
      const err = document.getElementById("app-lock-err");
      const pinVal = (inp?.value || "").trim();
      if (!/^\d{4,12}$/.test(pinVal)) {
        setFieldError(inp, "Enter your 4-12 digit PIN.");
        return;
      }
      const r = await apiFetch("/v1/security/app-lock/verify", {
        method: "POST",
        body: JSON.stringify({ pin: pinVal }),
      });
      if (r.ok) {
        clearFormErrors(alUnlockForm);
        unlockAppUi();
      } else {
        const d = await r.json().catch(() => ({}));
        const msg = d.detail || "Incorrect PIN.";
        setFieldError(inp, msg);
        if (err) { err.textContent = msg; err.hidden = true; }
      }
    });

    // App Lock settings form with field-level inline errors
    const alSettingsForm = document.getElementById("app-lock-settings-form");
    bindClearErrorsOnInput(alSettingsForm);
    alSettingsForm?.addEventListener("submit", async (e) => {
      e.preventDefault();
      clearFormErrors(alSettingsForm);
      const enabled = Boolean(document.getElementById("al-enable-chk")?.checked);
      const newPinEl = document.getElementById("al-new-pin");
      const curPinEl = document.getElementById("al-cur-pin");
      const pin = (newPinEl?.value || "").trim() || null;
      const current_pin = (curPinEl?.value || "").trim() || null;
      const timeout_sec = Number(document.getElementById("al-timeout-select")?.value || 300);

      let hasErr = false;
      if (enabled && !appLockEnabled && !pin) {
        setFieldError(newPinEl, "Choose a 4-12 digit PIN to enable App Lock.");
        hasErr = true;
      } else if (pin && !/^\d{4,12}$/.test(pin)) {
        setFieldError(newPinEl, "PIN must be 4-12 digits (numbers only).");
        hasErr = true;
      }
      if (!enabled && appLockEnabled && !current_pin) {
        setFieldError(curPinEl, "Enter your current PIN to disable App Lock.");
        hasErr = true;
      }
      if (hasErr) return;

      const r = await apiFetch("/v1/security/app-lock", {
        method: "POST",
        body: JSON.stringify({ enabled, pin, current_pin, timeout_sec }),
      });
      if (r.ok) {
        clearFormErrors(alSettingsForm);
        if (newPinEl) newPinEl.value = "";
        if (curPinEl) curPinEl.value = "";
        toast(enabled ? "App Lock saved" : "App Lock disabled", "success");
        await refreshAppLockStatus(false);
      } else {
        const d = await r.json().catch(() => ({}));
        const detail = String(d.detail || "Could not update App Lock");
        if (/current pin|wrong pin|incorrect/i.test(detail)) {
          setFieldError(curPinEl, detail);
        } else {
          setFieldError(newPinEl, detail);
        }
        clearFieldError(enabled ? curPinEl : newPinEl);
      }
    });

    // Secret Backup UI
    document.getElementById("sec-backup-gen-rk-btn")?.addEventListener("click", () => {
      const rk = generateRecoveryKey24();
      const box = document.getElementById("sec-rk-display");
      const inp = document.getElementById("sec-backup-secret");
      if (box) { box.textContent = rk; box.hidden = false; }
      if (inp) inp.value = rk;
      document.getElementById("sec-backup-type").value = "recovery_key";
      const dlBtn = document.getElementById("sec-backup-dl-rk-btn");
      if (dlBtn) {
        dlBtn.hidden = false;
        dlBtn.onclick = () => {
          const blob = new Blob([`NetChat Recovery Key:\n${rk}\n`], { type: "text/plain" });
          const a = document.createElement("a");
          a.href = URL.createObjectURL(blob);
          a.download = "netchat-recovery-key.txt";
          a.click();
          setTimeout(() => URL.revokeObjectURL(a.href), 1500);
        };
      }
    });
    document.getElementById("sec-backup-create-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const secret = document.getElementById("sec-backup-secret")?.value || "";
      const btype = document.getElementById("sec-backup-type")?.value || "pin";
      await createEncryptedBackup(secret, btype);
    });
    document.getElementById("sec-backup-restore-btn")?.addEventListener("click", async () => {
      const secret = document.getElementById("sec-backup-secret")?.value || "";
      await restoreEncryptedBackup(secret);
    });
    document.getElementById("sec-backup-delete-btn")?.addEventListener("click", async () => {
      const r = await apiFetch("/v1/e2ee/backup", { method: "DELETE" });
      if (r.ok) {
        toast("Encrypted backup deleted", "info");
        await refreshBackupStatus();
      }
    });

    // Two-Factor Authentication (TOTP + hashed recovery codes)
    const tfaSetupBtn = document.getElementById("tfa-setup-btn");
    const tfaSetupPanel = document.getElementById("tfa-setup-panel");
    const tfaSecretBox = document.getElementById("tfa-secret-display");
    const tfaEnableForm = document.getElementById("tfa-enable-form");
    const tfaDisableForm = document.getElementById("tfa-disable-form");
    const tfaRecWrap = document.getElementById("tfa-recovery-wrap");
    const tfaRecBox = document.getElementById("tfa-recovery-box");

    bindClearErrorsOnInput(tfaEnableForm);
    bindClearErrorsOnInput(tfaDisableForm);

    tfaSetupBtn?.addEventListener("click", async () => {
      const r = await apiFetch("/v1/security/2fa/setup", { method: "POST" });
      if (r.ok) {
        const d = await r.json();
        if (tfaSecretBox) tfaSecretBox.textContent = d.secret || "";
        if (tfaSetupPanel) tfaSetupPanel.hidden = false;
        if (tfaRecWrap) tfaRecWrap.hidden = true;
        document.getElementById("tfa-code-input")?.focus();
      } else {
        const e = await r.json().catch(() => ({}));
        toast(e.detail || "Could not start 2FA setup", "error");
      }
    });

    tfaEnableForm?.addEventListener("submit", async (e) => {
      e.preventDefault();
      clearFormErrors(tfaEnableForm);
      const codeEl = document.getElementById("tfa-code-input");
      const code = (codeEl?.value || "").trim().replace(/\s+/g, "");
      if (!/^\d{6}$/.test(code)) {
        setFieldError(codeEl, "Enter the 6-digit code from your authenticator app.");
        return;
      }
      const r = await apiFetch("/v1/security/2fa/enable", {
        method: "POST",
        body: JSON.stringify({ code }),
      });
      if (r.ok) {
        const d = await r.json();
        if (codeEl) codeEl.value = "";
        if (tfaSetupPanel) tfaSetupPanel.hidden = true;
        if (tfaRecBox && Array.isArray(d.recovery_codes)) {
          tfaRecBox.textContent = d.recovery_codes.join("\n");
          if (tfaRecWrap) tfaRecWrap.hidden = false;
        }
        toast("2FA enabled — save your recovery codes!", "success");
        await refresh2faStatus();
      } else {
        const err = await r.json().catch(() => ({}));
        setFieldError(codeEl, err.detail || "Invalid authenticator code.");
      }
    });

    tfaDisableForm?.addEventListener("submit", async (e) => {
      e.preventDefault();
      clearFormErrors(tfaDisableForm);
      const codeEl = document.getElementById("tfa-disable-code");
      const code = (codeEl?.value || "").trim();
      if (!code) {
        setFieldError(codeEl, "Enter a 6-digit or recovery code to disable 2FA.");
        return;
      }
      const r = await apiFetch("/v1/security/2fa/disable", {
        method: "POST",
        body: JSON.stringify({ code }),
      });
      if (r.ok) {
        if (codeEl) codeEl.value = "";
        if (tfaRecWrap) tfaRecWrap.hidden = true;
        toast("Two-factor authentication disabled", "info");
        await refresh2faStatus();
      } else {
        const err = await r.json().catch(() => ({}));
        setFieldError(codeEl, err.detail || "Invalid 2FA or recovery code.");
      }
    });
  }

  async function refresh2faStatus() {
    const lbl = document.getElementById("tfa-status-label");
    const setupBtn = document.getElementById("tfa-setup-btn");
    const disableForm = document.getElementById("tfa-disable-form");
    const setupPanel = document.getElementById("tfa-setup-panel");
    if (!lbl) return;
    try {
      const r = await apiFetch("/v1/security/2fa");
      if (!r.ok) return;
      const d = await r.json();
      const on = Boolean(d.enabled);
      lbl.textContent = on ? `Enabled (${d.recovery_codes_remaining || 0} recovery codes left)` : "Disabled";
      if (setupBtn) setupBtn.hidden = on;
      if (disableForm) disableForm.hidden = !on;
      if (on && setupPanel) setupPanel.hidden = true;
    } catch {}
  }

  return {
    initUi,
    getDeviceId: () => currentDeviceId,
    registerCurrentDevice,
    refreshDevicesPanel,
    refreshBackupStatus,
    refreshAppLockStatus,
    refresh2faStatus,
    lockApp,
    onLogout,
  };
}
