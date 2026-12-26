import { createAttachmentsController, crc32Bytes } from "/static/js/attachments.js";
import { createE2eeController } from "/static/js/e2ee.js";
import { initFrontendErrorReporter } from "/static/js/error_reporter.js";
import { createGroupsOrgController } from "/static/js/groups_org.js";
initFrontendErrorReporter();
import { localdb } from "/static/js/localdb.js";
import { apiUrl, bindClearErrorsOnInput, clearFieldError, clearFormErrors, initTheme, setFieldError, showToast, toast, toggleTheme, wsUrl } from "/static/js/ui.js";

// Version query string inherited from shell.js?v=<hash> for immutable CDN caching of lazy chunks
const ASSET_V = (() => {
  try { return new URL(import.meta.url).search || ""; } catch { return ""; }
})();
const _vendorLoads = new Map();
function loadVendorScript(src, isReady) {
  if (isReady()) return Promise.resolve(true);
  if (_vendorLoads.has(src)) return _vendorLoads.get(src);
  const p = new Promise((resolve) => {
    const s = document.createElement("script");
    s.src = `${src}${ASSET_V}`;
    s.async = true;
    s.onload = () => resolve(Boolean(isReady()));
    s.onerror = () => resolve(false);
    document.head.appendChild(s);
  });
  _vendorLoads.set(src, p);
  return p;
}
function scheduleIdle(fn) {
  if (typeof window.requestIdleCallback === "function") {
    window.requestIdleCallback(() => fn(), { timeout: 1500 });
  } else {
    setTimeout(fn, 600);
  }
}

const SESSION_KEY = "netchat_user_token";
const SOUND_KEY = "netchat_sound_on";
const NOTIF_KEY = "netchat_notif_on";
const DRAFT_PREFIX = "netchat_draft_";
const COMMON_PASSWORDS = new Set([
  "12345678", "123456789", "1234567890", "password", "password123",
  "qwerty123", "letmein1", "admin123", "welcome1", "iloveyou", "abc12345", "monkey123",
]);
const AVATAR_GRADIENTS = [
  "linear-gradient(135deg,#6366f1,#22d3ee)",
  "linear-gradient(135deg,#ec4899,#f43f5e)",
  "linear-gradient(135deg,#10b981,#14b8a6)",
  "linear-gradient(135deg,#f59e0b,#ef4444)",
  "linear-gradient(135deg,#8b5cf6,#ec4899)",
  "linear-gradient(135deg,#3b82f6,#6366f1)",
  "linear-gradient(135deg,#06b6d4,#3b82f6)",
  "linear-gradient(135deg,#84cc16,#10b981)",
  "linear-gradient(135deg,#f97316,#f59e0b)",
  "linear-gradient(135deg,#64748b,#334155)",
];
const EMOJIS = ["😊", "👋", "👍", "❤️", "😂", "🎉", "🔥", "🙏", "😢", "😮", "✅", "🚀"];
const FULL_REACTION_EMOJIS = [
  "❤️", "😆", "😮", "😢", "😠", "👍", "😂",
  "🙏", "🔥", "🎉", "🥳", "😍", "🤩", "😭",
  "🤯", "💯", "👏", "🙌", "🫶", "💔", "👀",
  "💀", "✨", "🚀", "✅", "❌", "🤔", "😴",
];
const CHAT_THEMES = [
  { id: "default_blue", label: "Classic", swatch: "#0084FF" },
  { id: "messenger_gradient", label: "Messenger", swatch: "linear-gradient(135deg, #0099FF, #A033FF)" },
  { id: "berry", label: "Berry", swatch: "linear-gradient(135deg, #E1306C, #833AB4)" },
  { id: "emerald", label: "Emerald", swatch: "linear-gradient(135deg, #10B981, #059669)" },
  { id: "sunset", label: "Sunset", swatch: "linear-gradient(135deg, #F97316, #EC4899)" },
  { id: "monochrome", label: "Mono", swatch: "#3A3B3C" },
];
const QUICK_EMOJI_CHOICES = ["👍", "❤️", "😂", "😮", "🔥", "🎉", "🚀", "🙏"];

let sessionToken = localStorage.getItem(SESSION_KEY) || sessionStorage.getItem(SESSION_KEY) || "";
let currentUser = null;
let ws = null;
let reconnectTimer = null;
let infoDrawerOpen = false;
let refreshConvInFlight = null;
let refreshConvTimer = null;

// Conversations & messages state
let conversations = []; // ordered list from server
let conversationsNextCursor = null;
let conversationsLoadingMore = false;
let convMessages = new Map(); // convId -> array of msgs (oldest -> newest)
let convHasMore = new Map(); // convId -> bool
let loadingOlder = false;
let activeConvId = null;
let outbox = new Map(); // client_msg_id -> msg obj
let typingState = new Map(); // convId -> Map<userId, { name, timer }>
let lastTypingSentAt = 0;
let typingStopTimer = null;
let onlineListenerAttached = false;
let pinnedCycleIdx = 0;
let ctxTargetConv = null;
let replyToMsg = null;
let editingMsg = null;
let msgMenuTarget = null;
let deleteTargetMsg = null;
let forwardTargetMsg = null;
let reactPopoverTargetMsg = null;
const ALLOWED_REACTIONS = ["❤️", "😆", "😮", "😢", "😠", "👍"];

function uuidv4() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  const bytes = new Uint8Array(16);
  if (typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function") {
    crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < 16; i++) bytes[i] = Math.floor(Math.random() * 256);
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

let usernameAvailable = false;
let displayEditedManually = false;
let pendingAvatarData = undefined;
let selectedAvatarColor = 0;
let listFilter = "all";
let listQuery = "";
let contactsList = [];
let activeRail = "chats";
let scanStream = null;
let scanRaf = null;
let attachments = null;
let e2ee = null;
let groupsOrg = null;
let richMedia = null;
let calling = null;
let ephemeral = null;
let privacySync = null;
let _richMediaPromise = null;
let _callingPromise = null;
let _ephemeralPromise = null;
let _privacySyncPromise = null;

function ensureRichMedia() {
  if (richMedia) return Promise.resolve(richMedia);
  if (_richMediaPromise) return _richMediaPromise;
  _richMediaPromise = import(`/static/js/rich_media.js${ASSET_V}`).then((mod) => {
    richMedia = mod.createRichMediaController({
      apiFetch,
      toast,
      getActiveConvId: () => activeConvId,
      getCurrentUser: () => currentUser,
      sendRichMessage,
      applyAvatarEl,
      updatePollInState,
    });
    richMedia.initModals();
    return richMedia;
  }).catch(() => {
    _richMediaPromise = null;
    return null;
  });
  return _richMediaPromise;
}

function ensureCalling() {
  if (calling) return Promise.resolve(calling);
  if (_callingPromise) return _callingPromise;
  _callingPromise = import(`/static/js/calling.js${ASSET_V}`).then((mod) => {
    calling = mod.createCallingController({
      apiFetch,
      toast,
      getWs: () => ws,
      getCurrentUser: () => currentUser,
      getContacts: () => contactsList,
      applyAvatarEl,
      onCallsUpdated: () => {
        if (activeRail === "calls") renderCallsView();
      },
    });
    calling.initUi();
    return calling;
  }).catch(() => {
    _callingPromise = null;
    return null;
  });
  return _callingPromise;
}

function ensureEphemeral() {
  if (ephemeral) return Promise.resolve(ephemeral);
  if (_ephemeralPromise) return _ephemeralPromise;
  _ephemeralPromise = import(`/static/js/ephemeral_social.js${ASSET_V}`).then((mod) => {
    ephemeral = mod.createEphemeralSocialController({
      apiFetch,
      toast,
      getWs: () => ws,
      getCurrentUser: () => currentUser,
      getActiveConvId: () => activeConvId,
      getConversations: () => conversations,
      applyAvatarEl,
      refreshConversations,
      onSocialUpdated: () => {
        renderStoriesNotesTray();
        if (activeRail === "stories") renderStoriesView();
      },
    });
    ephemeral.initModals();
    return ephemeral;
  }).catch(() => {
    _ephemeralPromise = null;
    return null;
  });
  return _ephemeralPromise;
}

function ensurePrivacySync() {
  if (privacySync) return Promise.resolve(privacySync);
  if (_privacySyncPromise) return _privacySyncPromise;
  _privacySyncPromise = import(`/static/js/privacy_sync.js${ASSET_V}`).then((mod) => {
    privacySync = mod.createPrivacySyncController({
      apiFetch,
      toast,
      getCurrentUser: () => currentUser,
      getE2ee: () => e2ee,
      applyAvatarEl,
      openConversation,
      refreshConversations,
      onForceLogout: (msg) => doLogout(msg),
    });
    privacySync.initUi();
    return privacySync;
  }).catch(() => {
    _privacySyncPromise = null;
    return null;
  });
  return _privacySyncPromise;
}
let pendingBackupUnlock = null;
let verifyScanCallback = null;
let pendingInviteCode = sessionStorage.getItem("netchat_pending_invite") || "";
let pendingGroupCode = sessionStorage.getItem("netchat_pending_group") || "";
const SENDER_COLORS = ["#818cf8", "#f472b6", "#34d399", "#fbbf24", "#a78bfa", "#22d3ee", "#fb923c", "#a3e635"];
function senderColor(uid) { return SENDER_COLORS[Math.abs(Number(uid || 0)) % SENDER_COLORS.length]; }

let soundEnabled = false;
let notifEnabled = false;
try {
  soundEnabled = localStorage.getItem(SOUND_KEY) === "true";
  notifEnabled = localStorage.getItem(NOTIF_KEY) === "true";
} catch {}

function storeToken(token, remember) {
  sessionToken = token;
  localStorage.removeItem(SESSION_KEY);
  sessionStorage.removeItem(SESSION_KEY);
  if (token) (remember ? localStorage : sessionStorage).setItem(SESSION_KEY, token);
}

async function apiFetch(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  if (sessionToken) headers.Authorization = `Bearer ${sessionToken}`;
  if (opts.body && typeof opts.body === "string" && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }
  const resp = await fetch(apiUrl(path), { ...opts, headers });
  if (resp.status === 401 && sessionToken) {
    doLogout("Session expired. Please log in again.");
    throw new Error("Unauthorized");
  }
  return resp;
}

function applyAvatarEl(el, userOrConv) {
  if (!el || !userOrConv) return;
  if (userOrConv.avatar_data) {
    el.style.backgroundImage = `url(${userOrConv.avatar_data})`;
    el.textContent = "";
  } else {
    el.style.backgroundImage = AVATAR_GRADIENTS[Number(userOrConv.avatar_color || 0) % AVATAR_GRADIENTS.length];
    const name = userOrConv.display_name || userOrConv.username || userOrConv.name || "?";
    el.textContent = name.slice(0, 2).toUpperCase();
  }
}

function convDisplayName(c) {
  if (c.type === "dm" && c.other_user) {
    return c.other_user.display_label || c.other_user.display_name || `@${c.other_user.username}`;
  }
  return c.name || `Group #${c.id}`;
}

function fmtListTime(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  const now = new Date();
  const startToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const startYest = startToday - 86400000;
  if (d.getTime() >= startToday) {
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }
  if (d.getTime() >= startYest) return "Yesterday";
  return d.toLocaleDateString();
}

function fmtDayLabel(ts) {
  const d = new Date((ts || Date.now() / 1000) * 1000);
  const now = new Date();
  const startToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const startYest = startToday - 86400000;
  if (d.getTime() >= startToday) return "Today";
  if (d.getTime() >= startYest) return "Yesterday";
  return d.toLocaleDateString();
}

function fmtLastSeen(ts) {
  if (!ts) return "Offline";
  const diffSec = Math.max(0, Math.floor(Date.now() / 1000) - Number(ts));
  if (diffSec < 60) return "Active just now";
  if (diffSec < 3600) return `Active ${Math.floor(diffSec / 60)}m ago`;
  if (diffSec < 86400) return `Active ${Math.floor(diffSec / 3600)}h ago`;
  const d = new Date(ts * 1000);
  const t = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return `Active ${fmtDayLabel(ts).toLowerCase()} at ${t}`;
}

function syncComposerActionButtons() {
  const inp = document.getElementById("conv-input");
  const sendBtn = document.getElementById("conv-send-btn");
  const quickBtn = document.getElementById("conv-quick-emoji-btn");
  if (!inp || !sendBtn || !quickBtn) return;
  const hasText = inp.value.trim().length > 0 || Boolean(editingMsg);
  sendBtn.hidden = !hasText;
  quickBtn.hidden = hasText;
}

function applyChatTheme(conv) {
  const view = document.getElementById("conv-view");
  if (view) {
    view.dataset.chatTheme = (conv && conv.theme_id) || "default_blue";
  }
  const quickBtn = document.getElementById("conv-quick-emoji-btn");
  if (quickBtn) {
    quickBtn.textContent = (conv && conv.quick_emoji) || "👍";
  }
}

function makeTickSvg(status, onRetry = null) {
  if (status === "failed") {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "tick-failed";
    btn.textContent = "! Retry";
    if (onRetry) btn.onclick = onRetry;
    return btn;
  }
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "2.1");
  svg.setAttribute("class", `tick-svg ${status === "read" ? "tick-read" : ""}`);

  if (status === "pending" || status === "sending") {
    svg.setAttribute("title", "Sending");
    const c = document.createElementNS("http://www.w3.org/2000/svg", "circle");
    c.setAttribute("cx", "12");
    c.setAttribute("cy", "12");
    c.setAttribute("r", "9");
    c.setAttribute("stroke-dasharray", "3 2.5");
    svg.appendChild(c);
  } else if (status === "sent") {
    svg.setAttribute("title", "Sent");
    const c = document.createElementNS("http://www.w3.org/2000/svg", "circle");
    c.setAttribute("cx", "12");
    c.setAttribute("cy", "12");
    c.setAttribute("r", "9");
    const p = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
    p.setAttribute("points", "8.5 12.5 11 15 15.5 9.5");
    svg.append(c, p);
  } else {
    svg.setAttribute("title", status === "read" ? "Seen" : "Delivered");
    const c = document.createElementNS("http://www.w3.org/2000/svg", "circle");
    c.setAttribute("cx", "12");
    c.setAttribute("cy", "12");
    c.setAttribute("r", "10");
    c.setAttribute("fill", "currentColor");
    c.setAttribute("stroke", "none");
    const p = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
    p.setAttribute("points", "8 12.5 10.8 15.2 16 9.5");
    p.setAttribute("stroke", "#0084FF");
    p.setAttribute("stroke-width", "2.3");
    p.setAttribute("stroke-linecap", "round");
    p.setAttribute("stroke-linejoin", "round");
    svg.append(c, p);
  }
  return svg;
}

function updateTabUnreadTitle() {
  const total = conversations.reduce((acc, c) => acc + (c.archived ? 0 : (c.unread_count || 0)), 0);
  document.title = total > 0 ? `(${total}) NetChat` : "NetChat";
}

function playNotifySound() {
  if (!soundEnabled) return;
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = "sine";
    osc.frequency.value = 660;
    gain.gain.value = 0.04;
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start();
    osc.stop(ctx.currentTime + 0.11);
  } catch {}
}

function maybeDesktopNotify(title, body) {
  if (!notifEnabled || !document.hidden) return;
  if ("Notification" in window && Notification.permission === "granted") {
    try { new Notification(title, { body }); } catch {}
  }
}

// --- Auth View ---
function switchAuthTab(tab) {
  const isLogin = tab !== "signup";
  document.getElementById("tab-login").classList.toggle("active", isLogin);
  document.getElementById("tab-signup").classList.toggle("active", !isLogin);
  document.getElementById("login-form").hidden = !isLogin;
  document.getElementById("signup-form").hidden = isLogin;
  if (window.location.hash !== (isLogin ? "#login" : "#signup")) {
    history.replaceState(null, "", isLogin ? "#login" : "#signup");
  }
}

function validateSignupState() {
  const u = document.getElementById("reg-username").value.trim();
  const full = document.getElementById("reg-fullname").value.trim();
  const disp = document.getElementById("reg-displayname").value.trim();
  const pw = document.getElementById("reg-password").value;
  const conf = document.getElementById("reg-confirm").value;

  const lenOk = pw.length >= 8 && pw.length <= 72;
  const notUserOk = !u || pw.toLowerCase() !== u.toLowerCase();
  const notCommonOk = !COMMON_PASSWORDS.has(pw.toLowerCase());

  document.getElementById("rule-len").classList.toggle("pass", lenOk);
  document.getElementById("rule-not-user").classList.toggle("pass", notUserOk && pw.length > 0);
  document.getElementById("rule-not-common").classList.toggle("pass", notCommonOk && pw.length > 0);

  let score = 0;
  if (lenOk) score += 35;
  if (/[A-Z]/.test(pw) && /[a-z]/.test(pw)) score += 25;
  if (/[0-9]/.test(pw)) score += 20;
  if (/[^A-Za-z0-9]/.test(pw)) score += 20;
  if (!notCommonOk || !notUserOk) score = Math.min(score, 25);

  const fill = document.getElementById("reg-strength-fill");
  fill.style.width = `${pw ? Math.max(15, score) : 0}%`;
  fill.style.background = score >= 75 ? "var(--success)" : score >= 45 ? "var(--warning)" : "var(--danger)";

  const confHint = document.getElementById("reg-confirm-hint");
  const match = pw.length > 0 && pw === conf;
  if (conf.length > 0 && !match) {
    confHint.textContent = "Passwords do not match.";
    confHint.className = "field-hint err";
    confHint.hidden = false;
  } else {
    confHint.hidden = true;
  }

  const ready = usernameAvailable && full.length >= 2 && disp.length >= 1 && lenOk && notUserOk && notCommonOk && match;
  document.getElementById("signup-submit").disabled = !ready;
}

function initAuthHandlers() {
  document.getElementById("tab-login").onclick = () => switchAuthTab("login");
  document.getElementById("tab-signup").onclick = () => switchAuthTab("signup");
  document.getElementById("auth-theme-btn").onclick = () => { toggleTheme(); syncThemeButtons(); };

  const bindPwToggle = (btnId, inpId) => {
    document.getElementById(btnId).onclick = () => {
      const inp = document.getElementById(inpId);
      const show = inp.type === "password";
      inp.type = show ? "text" : "password";
      document.getElementById(btnId).textContent = show ? "Hide" : "Show";
    };
  };
  bindPwToggle("login-pw-toggle", "login-password");
  bindPwToggle("reg-pw-toggle", "reg-password");

  const loginFormEl = document.getElementById("login-form");
  const login2faWrap = document.getElementById("login-2fa-wrap");
  const login2faInput = document.getElementById("login-2fa-code");
  let pending2faChallenge = null;
  bindClearErrorsOnInput(loginFormEl);
  document.getElementById("login-username").addEventListener("input", () => {
    pending2faChallenge = null;
    if (login2faWrap) login2faWrap.hidden = true;
  });
  loginFormEl.onsubmit = async (e) => {
    e.preventDefault();
    clearFormErrors(loginFormEl);
    const errEl = document.getElementById("login-error");
    const uEl = document.getElementById("login-username");
    const pEl = document.getElementById("login-password");
    const btn = document.getElementById("login-submit");
    const uVal = uEl.value.trim();
    const pVal = pEl.value;
    let bad = false;
    if (!uVal) { setFieldError(uEl, "Enter your username."); bad = true; }
    if (!pVal) { setFieldError(pEl, "Enter your password."); bad = true; }
    if (bad) return;
    errEl.hidden = true;

    if (pending2faChallenge) {
      const code = (login2faInput?.value || "").trim();
      if (!code) { setFieldError(login2faInput, "Enter your 6-digit authenticator or recovery code."); return; }
      btn.disabled = true;
      btn.textContent = "Verifying...";
      try {
        const resp = await fetch(apiUrl("/api/auth/login/2fa"), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ challenge_token: pending2faChallenge, code }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          setFieldError(login2faInput, data.detail || "Invalid 2FA or recovery code.");
          if (resp.status === 401 && /expired|invalid.*challenge/i.test(String(data.detail || ""))) {
            pending2faChallenge = null;
            if (login2faWrap) login2faWrap.hidden = true;
          }
          return;
        }
        pending2faChallenge = null;
        if (login2faWrap) login2faWrap.hidden = true;
        if (login2faInput) login2faInput.value = "";
        storeToken(data.token, document.getElementById("login-remember").checked);
        currentUser = data.user;
        pEl.value = "";
        enterAppShell(pVal);
      } finally {
        btn.disabled = false;
        btn.textContent = pending2faChallenge ? "Verify & Log in" : "Log in";
      }
      return;
    }

    btn.disabled = true;
    btn.textContent = "Logging in...";
    try {
      const resp = await fetch(apiUrl("/api/auth/login"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username: uVal, password: pVal }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        const detail = data.retry_after
          ? `Too many failed attempts. Try again in ${data.retry_after}s.`
          : data.detail || "Invalid username or password";
        if (/username/i.test(detail) && !/password/i.test(detail)) setFieldError(uEl, detail);
        else if (/password/i.test(detail) && !/username/i.test(detail)) setFieldError(pEl, detail);
        else { errEl.textContent = detail; errEl.hidden = false; }
        return;
      }
      if (data.requires_2fa && data.challenge_token) {
        pending2faChallenge = data.challenge_token;
        if (login2faWrap) login2faWrap.hidden = false;
        if (login2faInput) { login2faInput.value = ""; login2faInput.focus(); }
        showToast("Enter your 2FA authenticator or recovery code.", { type: "info", duration: 4000 });
        btn.textContent = "Verify & Log in";
        return;
      }
      storeToken(data.token, document.getElementById("login-remember").checked);
      currentUser = data.user;
      pEl.value = "";
      enterAppShell(pVal);
    } finally {
      btn.disabled = false;
      btn.textContent = pending2faChallenge ? "Verify & Log in" : "Log in";
    }
  };

  let availTimer = null;
  const regUser = document.getElementById("reg-username");
  const regHint = document.getElementById("reg-username-hint");
  regUser.oninput = () => {
    usernameAvailable = false;
    validateSignupState();
    clearTimeout(availTimer);
    const val = regUser.value.trim();
    if (!val) { regHint.hidden = true; return; }
    availTimer = setTimeout(async () => {
      try {
        const resp = await fetch(apiUrl(`/api/auth/username-available?u=${encodeURIComponent(val)}`));
        const data = await resp.json();
        usernameAvailable = Boolean(data.available);
        regHint.textContent = data.available ? "Username is available" : (data.reason || "Unavailable");
        regHint.className = `field-hint ${data.available ? "ok" : "err"}`;
        regHint.hidden = false;
        validateSignupState();
      } catch {}
    }, 350);
  };

  const regFull = document.getElementById("reg-fullname");
  const regDisp = document.getElementById("reg-displayname");
  regFull.oninput = () => { if (!displayEditedManually) regDisp.value = regFull.value.slice(0, 30); validateSignupState(); };
  regDisp.oninput = () => { displayEditedManually = regDisp.value.trim().length > 0; validateSignupState(); };
  document.getElementById("reg-password").oninput = validateSignupState;
  document.getElementById("reg-confirm").oninput = validateSignupState;

  const signupFormEl = document.getElementById("signup-form");
  bindClearErrorsOnInput(signupFormEl);
  signupFormEl.onsubmit = async (e) => {
    e.preventDefault();
    clearFormErrors(signupFormEl);
    const errEl = document.getElementById("signup-error");
    const pwEl = document.getElementById("reg-password");
    const cfEl = document.getElementById("reg-confirm");
    const btn = document.getElementById("signup-submit");
    const uVal = regUser.value.trim();
    const fVal = regFull.value.trim();
    const dVal = regDisp.value.trim();
    const pVal = pwEl.value;
    const cVal = cfEl.value;
    let bad = false;
    if (!/^[a-zA-Z0-9_.]{3,20}$/.test(uVal)) {
      setFieldError(regUser, "Use 3-20 characters: letters, numbers, _ or .");
      bad = true;
    }
    if (!fVal) { setFieldError(regFull, "Full name is required."); bad = true; }
    if (!dVal) { setFieldError(regDisp, "Display name is required."); bad = true; }
    if (pVal.length < 8 || pVal.length > 72) {
      setFieldError(pwEl, "Password must be 8 to 72 characters.");
      bad = true;
    }
    if (cVal !== pVal) {
      setFieldError(cfEl, "Passwords do not match.");
      bad = true;
    }
    if (bad) return;
    errEl.hidden = true;
    btn.disabled = true;
    btn.textContent = "Creating account...";
    try {
      const resp = await fetch(apiUrl("/api/auth/register"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username: uVal,
          full_name: fVal,
          display_name: dVal,
          password: pVal,
        }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        const detail = String(data.detail || "Registration failed");
        if (/username/i.test(detail)) setFieldError(regUser, detail);
        else if (/password/i.test(detail)) setFieldError(pwEl, detail);
        else if (/full.?name/i.test(detail)) setFieldError(regFull, detail);
        else if (/display.?name/i.test(detail)) setFieldError(regDisp, detail);
        else { errEl.textContent = detail; errEl.hidden = false; }
        return;
      }
      storeToken(data.token, true);
      currentUser = data.user;
      enterAppShell(pVal);
    } finally {
      btn.disabled = false;
      btn.textContent = "Create account";
    }
  };
}

// --- Chat List & Conversations ---
function syncThemeButtons() {
  const isLight = document.documentElement.getAttribute("data-theme") === "light";
  const lbl = isLight ? "Dark" : "Light";
  const b1 = document.getElementById("auth-theme-btn");
  const b2 = document.getElementById("settings-theme-btn");
  if (b1) b1.textContent = lbl;
  if (b2) b2.textContent = lbl;
}

function showDetailPane(mode) {
  document.getElementById("empty-detail").hidden = mode !== "empty";
  document.getElementById("conv-view").hidden = mode !== "conv";
  document.getElementById("settings-view").hidden = mode !== "settings";
  const shell = document.getElementById("app-shell");
  if (mode === "empty") shell.classList.remove("mobile-detail");
  else shell.classList.add("mobile-detail");
}

function scheduleRefreshConversations(delayMs = 250) {
  if (refreshConvTimer) clearTimeout(refreshConvTimer);
  refreshConvTimer = setTimeout(() => {
    refreshConvTimer = null;
    refreshConversations();
  }, delayMs);
}

async function refreshConversations() {
  if (refreshConvInFlight) return refreshConvInFlight;
  refreshConvInFlight = (async () => {
    try {
      const resp = await apiFetch("/v1/conversations?limit=30");
      if (!resp.ok) return;
      const data = await resp.json();
      conversations = Array.isArray(data) ? data : (data.items || []);
      conversationsNextCursor = Array.isArray(data) ? null : (data.next_cursor || null);
      if (currentUser) localdb.saveConversations(currentUser.id, conversations);
      renderStoriesNotesTray();
      renderChatList();
      if (activeRail === "calls") renderCallsView();
      else if (activeRail === "people") renderPeopleView();
      else if (activeRail === "stories") renderStoriesView();
      updateTabUnreadTitle();
      if (activeConvId !== null) {
        updateConvHeader();
        renderPinnedBar();
      }
    } catch {} finally {
      refreshConvInFlight = null;
    }
  })();
  return refreshConvInFlight;
}

async function loadMoreConversations() {
  if (!conversationsNextCursor || conversationsLoadingMore) return;
  conversationsLoadingMore = true;
  try {
    const resp = await apiFetch(`/v1/conversations?cursor=${encodeURIComponent(conversationsNextCursor)}&limit=30`);
    if (!resp.ok) return;
    const data = await resp.json();
    const more = data.items || [];
    conversationsNextCursor = data.next_cursor || null;
    const seen = new Set(conversations.map((c) => c.id));
    for (const c of more) {
      if (!seen.has(c.id)) conversations.push(c);
    }
    if (currentUser) localdb.saveConversations(currentUser.id, conversations);
    renderChatList();
  } catch {} finally {
    conversationsLoadingMore = false;
  }
}

function renderStoriesNotesTray() {
  const tray = document.getElementById("stories-notes-tray");
  if (!tray) return;
  tray.hidden = activeRail !== "chats";
  if (tray.hidden) return;
  const onlineDms = conversations.filter((c) => c.type === "dm" && c.other_user && c.other_user.online);
  if (ephemeral) {
    ephemeral.renderTray(tray, onlineDms, (cid) => openConversation(cid));
    return;
  }
  tray.replaceChildren();

  // Your Note card
  if (currentUser) {
    const noteBtn = document.createElement("button");
    noteBtn.type = "button";
    noteBtn.className = "tray-item";
    const pill = document.createElement("span");
    pill.className = "tray-note-pill";
    pill.textContent = "+ Note";
    const ring = document.createElement("div");
    ring.className = "tray-avatar-ring";
    const av = document.createElement("span");
    av.className = "avatar-circle";
    applyAvatarEl(av, currentUser);
    ring.appendChild(av);
    const nm = document.createElement("span");
    nm.className = "tray-name";
    nm.textContent = "Your note";
    noteBtn.append(pill, ring, nm);
    noteBtn.onclick = () => toast("24h Notes & Stories coming in the next step.", "info");
    tray.appendChild(noteBtn);
  }

  // Active friends from DM conversations
  const seenUids = new Set();
  for (const c of conversations) {
    if (c.type !== "dm" || !c.other_user || !c.other_user.online) continue;
    if (seenUids.has(c.other_user.id)) continue;
    seenUids.add(c.other_user.id);
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "tray-item";
    const ring = document.createElement("div");
    ring.className = "tray-avatar-ring avatar-wrap";
    const av = document.createElement("span");
    av.className = "avatar-circle";
    applyAvatarEl(av, c.other_user);
    const dot = document.createElement("span");
    dot.className = "avatar-online-dot";
    ring.append(av, dot);
    const nm = document.createElement("span");
    nm.className = "tray-name";
    nm.textContent = c.other_user.display_label || c.other_user.display_name || c.other_user.username;
    btn.append(ring, nm);
    btn.onclick = () => openConversation(c.id);
    tray.appendChild(btn);
  }
}

function buildConversationRow(c) {
  const name = convDisplayName(c);
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = `chat-list-row ${activeConvId === c.id ? "active" : ""} ${c.unread_count > 0 ? "unread" : ""}`;

  const avWrap = document.createElement("div");
  avWrap.className = "avatar-wrap";
  const av = document.createElement("span");
  av.className = "avatar-circle";
  applyAvatarEl(av, c.type === "dm" && c.other_user ? c.other_user : c);
  avWrap.appendChild(av);
  if (c.type === "dm" && c.other_user && c.other_user.online) {
    const dot = document.createElement("span");
    dot.className = "avatar-online-dot";
    avWrap.appendChild(dot);
  }

  const mid = document.createElement("div");
  mid.style.cssText = "flex:1;min-width:0;";
  const topRow = document.createElement("div");
  topRow.style.cssText = "display:flex;justify-content:space-between;align-items:center;gap:6px;";
  const title = document.createElement("strong");
  title.style.cssText = "white-space:nowrap;overflow:hidden;text-overflow:ellipsis;";
  title.textContent = name;
  const timeEl = document.createElement("span");
  timeEl.className = "muted";
  timeEl.style.fontSize = "11px";
  timeEl.textContent = c.last_message ? fmtListTime(c.last_message.ts) : "";
  topRow.append(title, timeEl);

  const botRow = document.createElement("div");
  botRow.style.cssText = "display:flex;align-items:center;gap:5px;font-size:12px;";
  botRow.className = "muted";
  if (c.last_message && currentUser && c.last_message.sender_id === currentUser.id && c.last_message.tick) {
    botRow.appendChild(makeTickSvg(c.last_message.tick));
  }
  const prev = document.createElement("span");
  prev.style.cssText = "flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;";
  prev.textContent = c.last_message
    ? `${c.last_message.sender_display_label || c.last_message.sender_username}: ${c.last_message.text}`
    : "No messages yet";
  botRow.appendChild(prev);

  if (c.pinned) {
    const pin = document.createElement("span");
    pin.textContent = "📌";
    botRow.appendChild(pin);
  }
  if (c.muted_until !== null && c.muted_until !== undefined && (c.muted_until === 0 || c.muted_until > Date.now() / 1000)) {
    const mt = document.createElement("span");
    mt.textContent = "🔇";
    botRow.appendChild(mt);
  }
  if (c.unread_count > 0 || c.is_unread_marked) {
    const badge = document.createElement("span");
    badge.className = "badge badge-primary";
    const wasMentioned = Boolean(
      currentUser &&
      c.last_message &&
      Array.isArray(c.last_message.mentions) &&
      c.last_message.mentions.some((mm) => Number(mm.user_id) === Number(currentUser.id))
    );
    badge.textContent = c.unread_count > 0 ? (wasMentioned ? `@ ${c.unread_count}` : String(c.unread_count)) : "•";
    botRow.appendChild(badge);
  }

  mid.append(topRow, botRow);
  btn.append(avWrap, mid);
  btn.onclick = () => openConversation(c.id);
  btn.oncontextmenu = (e) => {
    e.preventDefault();
    openChatContextMenu(e.clientX, e.clientY, c);
  };
  return btn;
}

function renderChatList() {
  const container = document.getElementById("chat-list-items");
  container.replaceChildren();
  const q = listQuery.trim().toLowerCase();

  const archChip = document.getElementById("chip-archived");
  if (archChip) {
    const archCount = conversations.filter((c) => c.archived).length;
    archChip.textContent = archCount > 0 ? `Archived (${archCount})` : "Archived";
  }

  const visible = [];
  for (const c of conversations) {
    if (listFilter === "archived" && !c.archived) continue;
    if (c.archived && listFilter !== "archived") continue;
    if (listFilter === "unread" && (!c.unread_count || c.unread_count <= 0)) continue;
    if (listFilter === "groups" && c.type !== "group") continue;
    const name = convDisplayName(c);
    if (q && !name.toLowerCase().includes(q)) continue;
    visible.push(c);
  }

  if (visible.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty-detail";
    empty.textContent = q ? "No conversations match your search." : "No conversations here yet.";
    container.appendChild(empty);
    return;
  }

  const pinned = visible.filter((c) => c.pinned);
  const recent = visible.filter((c) => !c.pinned);

  if (pinned.length > 0) {
    const pHdr = document.createElement("div");
    pHdr.className = "list-section-label";
    pHdr.textContent = "Pinned";
    container.appendChild(pHdr);
    for (const c of pinned) container.appendChild(buildConversationRow(c));
  }

  if (recent.length > 0) {
    if (pinned.length > 0) {
      const rHdr = document.createElement("div");
      rHdr.className = "list-section-label";
      rHdr.textContent = "Recent";
      container.appendChild(rHdr);
    }
    for (const c of recent) container.appendChild(buildConversationRow(c));
  }

  if (conversationsNextCursor) {
    const moreBtn = document.createElement("button");
    moreBtn.type = "button";
    moreBtn.className = "btn btn-ghost chat-load-more-btn";
    moreBtn.textContent = conversationsLoadingMore ? "Loading..." : "Load more chats";
    moreBtn.onclick = () => loadMoreConversations();
    container.appendChild(moreBtn);
  }
}

function renderCallsView() {
  const wrap = document.getElementById("calls-sub-view");
  if (!wrap) return;
  if (calling) {
    calling.renderCallsTab(wrap, listQuery);
    return;
  }
  wrap.replaceChildren();

  const histCard = document.createElement("div");
  histCard.className = "sub-card";
  const ht = document.createElement("strong");
  ht.textContent = "Recent Calls";
  const hp = document.createElement("span");
  hp.className = "muted";
  hp.style.fontSize = "12px";
  hp.textContent = "No recent calls yet. Start an audio or video call with a contact below.";
  histCard.append(ht, hp);
  wrap.appendChild(histCard);

  const q = listQuery.trim().toLowerCase();
  const cCard = document.createElement("div");
  cCard.className = "sub-card";
  const ctHdr = document.createElement("strong");
  ctHdr.textContent = "Start a Call";
  cCard.appendChild(ctHdr);

  const filtered = contactsList.filter((ct) => !q || `${ct.display_label} ${ct.username}`.toLowerCase().includes(q));
  if (!filtered.length) {
    const none = document.createElement("span");
    none.className = "muted";
    none.style.fontSize = "12px";
    none.textContent = "Add contacts to place quick audio or video calls.";
    cCard.appendChild(none);
  } else {
    for (const ct of filtered) {
      const row = document.createElement("div");
      row.className = "session-row";
      const left = document.createElement("div");
      left.style.cssText = "display:flex;align-items:center;gap:8px;min-width:0;";
      const av = document.createElement("span");
      av.className = "avatar-circle sm";
      applyAvatarEl(av, ct);
      const nm = document.createElement("span");
      nm.style.cssText = "white-space:nowrap;overflow:hidden;text-overflow:ellipsis;";
      nm.textContent = ct.display_label;
      left.append(av, nm);

      const acts = document.createElement("div");
      acts.style.cssText = "display:flex;gap:6px;";
      const aBtn = document.createElement("button");
      aBtn.type = "button"; aBtn.className = "btn-icon"; aBtn.textContent = "📞"; aBtn.title = "Audio call";
      aBtn.onclick = () => toast(`Audio call with ${ct.display_label} (WebRTC signaling next step)`, "info");
      const vBtn = document.createElement("button");
      vBtn.type = "button"; vBtn.className = "btn-icon"; vBtn.textContent = "📹"; vBtn.title = "Video call";
      vBtn.onclick = () => toast(`Video call with ${ct.display_label} (WebRTC signaling next step)`, "info");
      acts.append(aBtn, vBtn);
      row.append(left, acts);
      cCard.appendChild(row);
    }
  }
  wrap.appendChild(cCard);
}

function renderPeopleView() {
  const wrap = document.getElementById("people-sub-view");
  if (!wrap) return;
  if (groupsOrg) {
    groupsOrg.renderPeopleView(wrap, listQuery);
    return;
  }
}

function renderStoriesView() {
  const wrap = document.getElementById("stories-sub-view");
  if (!wrap) return;
  if (ephemeral) {
    ephemeral.renderStoriesTab(wrap);
    return;
  }
  wrap.replaceChildren();

  const grid = document.createElement("div");
  grid.className = "stories-grid";

  const addCard = document.createElement("button");
  addCard.type = "button";
  addCard.className = "story-card add-story";
  const plus = document.createElement("div");
  plus.className = "story-add-plus";
  plus.textContent = "+";
  const addLbl = document.createElement("strong");
  addLbl.textContent = "Add Story";
  addCard.append(plus, addLbl);
  addCard.onclick = () => toast("Stories composer coming in the next step.", "info");
  grid.appendChild(addCard);

  const emptyCard = document.createElement("div");
  emptyCard.className = "story-card";
  const et = document.createElement("strong");
  et.textContent = "Friends' Stories";
  const es = document.createElement("span");
  es.className = "muted";
  es.style.fontSize = "12px";
  es.textContent = "Active 24h stories from your friends will appear here.";
  emptyCard.append(et, es);
  grid.appendChild(emptyCard);

  wrap.appendChild(grid);
}

function openChatContextMenu(x, y, conv) {
  ctxTargetConv = conv;
  const menu = document.getElementById("chat-ctx-menu");
  menu.style.left = `${Math.min(x, window.innerWidth - 180)}px`;
  menu.style.top = `${Math.min(y, window.innerHeight - 240)}px`;
  menu.hidden = false;
}

function setPeerTyping(convId, userId, displayName, isOn) {
  let map = typingState.get(convId);
  if (!map) {
    map = new Map();
    typingState.set(convId, map);
  }
  const existing = map.get(userId);
  if (existing && existing.timer) clearTimeout(existing.timer);
  if (!isOn) {
    map.delete(userId);
    if (map.size === 0) typingState.delete(convId);
  } else {
    const timer = setTimeout(() => {
      const m = typingState.get(convId);
      if (m) {
        m.delete(userId);
        if (m.size === 0) typingState.delete(convId);
      }
      if (activeConvId === convId) {
        updateConvHeader();
        renderTypingIndicator(convId);
      }
    }, 4000);
    map.set(userId, { name: displayName || "Someone", timer });
  }
  if (activeConvId === convId) {
    updateConvHeader();
    renderTypingIndicator(convId);
  }
}

function getTypingText(convId) {
  const map = typingState.get(convId);
  if (!map || map.size === 0) return "";
  const names = Array.from(map.values()).map((v) => v.name);
  if (names.length === 1) return `${names[0]} is typing...`;
  return `${names[0]} & ${names.length - 1} other${names.length > 2 ? "s" : ""} typing...`;
}

function renderTypingIndicator(convId) {
  const wrap = document.getElementById("conv-typing-indicator");
  const lbl = document.getElementById("conv-typing-label");
  if (!wrap || !lbl) return;
  const txt = getTypingText(convId);
  if (!txt || activeConvId !== convId) {
    wrap.hidden = true;
    return;
  }
  lbl.textContent = txt;
  wrap.hidden = false;
}

function emitTypingStop() {
  if (typingStopTimer) {
    clearTimeout(typingStopTimer);
    typingStopTimer = null;
  }
  if (activeConvId !== null && ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: "typing:stop", conversation_id: activeConvId }));
  }
}

function renderPinnedBar() {
  const bar = document.getElementById("conv-pinned-bar");
  const snipEl = document.getElementById("conv-pinned-snippet");
  const lblEl = document.getElementById("conv-pinned-label");
  const nextBtn = document.getElementById("conv-pinned-next");
  if (!bar || !snipEl || !lblEl) return;
  const c = conversations.find((x) => x.id === activeConvId);
  const pins = (c && Array.isArray(c.pinned_messages)) ? c.pinned_messages : [];
  if (!pins.length) {
    bar.hidden = true;
    return;
  }
  pinnedCycleIdx = pinnedCycleIdx % pins.length;
  const p = pins[pinnedCycleIdx];
  lblEl.textContent = pins.length > 1 ? `Pinned message (${pinnedCycleIdx + 1}/${pins.length})` : "Pinned message";
  let snip = p.text || "";
  if (p.e2ee && activeConvId !== null) {
    const localMatch = (convMessages.get(activeConvId) || []).find((m) => Number(m.id) === Number(p.id));
    if (localMatch && localMatch.text && !localMatch._decryptFailed) snip = localMatch.text;
  }
  snipEl.textContent = `${p.sender_display_name || p.sender_username}: ${snip}`;
  if (nextBtn) {
    nextBtn.hidden = pins.length <= 1;
    nextBtn.textContent = `${pinnedCycleIdx + 1}/${pins.length}`;
  }
  bar.hidden = false;
}

function updateConvHeader() {
  const c = conversations.find((x) => x.id === activeConvId);
  if (!c) return;
  applyChatTheme(c);
  applyAvatarEl(document.getElementById("conv-avatar"), c.type === "dm" && c.other_user ? c.other_user : c);
  document.getElementById("conv-title").textContent = convDisplayName(c);
  const onlineDot = document.getElementById("conv-online-dot");
  if (onlineDot) {
    onlineDot.hidden = !(c.type === "dm" && c.other_user && c.other_user.online);
  }
  const pill = document.getElementById("conv-users-pill");
  if (c.type === "group") {
    pill.textContent = `${c.member_count || 0} members`;
    pill.hidden = false;
  } else {
    pill.hidden = true;
  }

  const sub = document.getElementById("conv-subtitle");
  const typingTxt = getTypingText(c.id);
  if (typingTxt) {
    sub.textContent = typingTxt;
  } else if (c.type === "dm" && c.other_user) {
    sub.textContent = c.other_user.online ? "Active now" : fmtLastSeen(c.other_user.last_seen_at);
  } else {
    sub.textContent = c.description || "Group conversation";
  }
  const blocked = Boolean(c.type === "dm" && c.other_user && c.other_user.is_blocked_by_me);
  const announceLocked = Boolean(c.type === "group" && c.announce_only && c.my_role !== "admin");
  const isDmE2ee = Boolean(c.type === "dm" && c.e2ee);
  const badge = document.getElementById("conv-e2ee-badge");
  const warnBar = document.getElementById("conv-key-warn-banner");
  if (badge) {
    badge.hidden = !isDmE2ee;
    badge.textContent = "🔒";
    badge.className = "";
    if (isDmE2ee && c.other_user && e2ee) {
      e2ee.getSafetyNumberForPeer(c.other_user.id).then((sn) => {
        if (!sn || activeConvId !== c.id) return;
        if (sn.keyChangedWarning) {
          badge.textContent = "⚠️";
          badge.className = "e2ee-shield-warn";
          badge.title = "Security code changed";
          if (warnBar) warnBar.hidden = false;
        } else if (sn.verified) {
          badge.textContent = "🛡️";
          badge.className = "e2ee-shield-ok";
          badge.title = "End-to-end encrypted & verified";
          if (warnBar) warnBar.hidden = true;
        } else {
          badge.textContent = "🔒";
          badge.title = "End-to-end encrypted";
          if (warnBar) warnBar.hidden = true;
        }
      });
    } else if (warnBar) {
      warnBar.hidden = true;
    }
  }
  const blkBanner = document.getElementById("conv-blocked-banner");
  const compWrap = document.getElementById("conv-composer-wrap");
  if (blkBanner && compWrap) {
    blkBanner.hidden = !blocked;
    compWrap.hidden = blocked || Boolean(c.is_request);
  }
  groupsOrg?.renderRequestBanner(c);
  const inp = document.getElementById("conv-input");
  const sbtn = document.getElementById("conv-send-btn");
  const qbtn = document.getElementById("conv-quick-emoji-btn");
  if (inp && sbtn) {
    inp.disabled = announceLocked;
    sbtn.disabled = announceLocked;
    if (qbtn) qbtn.disabled = announceLocked;
    inp.placeholder = announceLocked
      ? "Only group admins can send messages"
      : isDmE2ee
        ? "Aa (encrypted)"
        : "Aa";
  }
  syncComposerActionButtons();
  ephemeral?.applyVanishUi(c);
  if (infoDrawerOpen) renderInfoDrawer();
}

function isSmartGrouped(prevMsg, curMsg) {
  if (!prevMsg || !curMsg) return false;
  if (prevMsg.kind === "system" || curMsg.kind === "system") return false;
  if (prevMsg.deleted || curMsg.deleted) return false;
  if (prevMsg.blocked_sender || curMsg.blocked_sender) return false;
  if (Number(prevMsg.sender_id) !== Number(curMsg.sender_id)) return false;
  if (fmtDayLabel(prevMsg.ts) !== fmtDayLabel(curMsg.ts)) return false;
  const dt = Number(curMsg.ts || 0) - Number(prevMsg.ts || 0);
  return dt >= 0 && dt <= 120;
}

function renderMessages(convId, preserveScroll = false) {
  const box = document.getElementById("conv-messages");
  const prevHeight = box.scrollHeight;
  const prevTop = box.scrollTop;
  const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 60;

  box.replaceChildren();
  const list = convMessages.get(convId) || [];
  const conv = conversations.find((x) => x.id === convId);
  const lastReadId = conv ? Number(conv.last_read_message_id || 0) : 0;
  let shownUnreadDivider = false;
  let lastDay = "";

  const seenByMsgId = new Map();
  if (conv && Array.isArray(conv.member_reads)) {
    for (const mr of conv.member_reads) {
      const rid = Number(mr.last_read_message_id || 0);
      if (!rid) continue;
      let targetMid = null;
      for (let i = list.length - 1; i >= 0; i--) {
        if (list[i].id && Number(list[i].id) <= rid && !list[i].deleted) {
          targetMid = Number(list[i].id);
          break;
        }
      }
      if (targetMid) {
        if (!seenByMsgId.has(targetMid)) seenByMsgId.set(targetMid, []);
        seenByMsgId.get(targetMid).push(mr);
      }
    }
  }

  if (conv && conv.type === "dm" && conv.e2ee) {
    const eb = document.createElement("div");
    eb.className = "e2ee-banner";
    eb.textContent = "🔒 Messages are end to end encrypted. Not even the server can read them.";
    box.appendChild(eb);
  }

  if (list.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty-detail";
    empty.textContent = "No messages yet. Say hello!";
    box.appendChild(empty);
    return;
  }

  for (let idx = 0; idx < list.length; idx++) {
    const m = list[idx];
    let photoGridGroup = null;
    if (
      !m.deleted &&
      m.kind === "file" &&
      m.attachment &&
      m.attachment.batch_id &&
      (m.attachment.kind === "image" || m.attachment.kind === "video")
    ) {
      const bid = m.attachment.batch_id;
      const grp = [m];
      while (idx + 1 < list.length) {
        const nxt = list[idx + 1];
        if (
          !nxt.deleted &&
          nxt.kind === "file" &&
          nxt.sender_id === m.sender_id &&
          nxt.attachment &&
          nxt.attachment.batch_id === bid &&
          (nxt.attachment.kind === "image" || nxt.attachment.kind === "video")
        ) {
          grp.push(nxt);
          idx += 1;
        } else {
          break;
        }
      }
      if (grp.length > 1) photoGridGroup = grp;
    }
    const day = fmtDayLabel(m.ts);
    if (day !== lastDay) {
      lastDay = day;
      const dd = document.createElement("div");
      dd.className = "day-divider";
      dd.textContent = day;
      box.appendChild(dd);
    }

    if (!shownUnreadDivider && lastReadId > 0 && m.id > lastReadId && currentUser && m.sender_id !== currentUser.id) {
      shownUnreadDivider = true;
      const ud = document.createElement("div");
      ud.className = "unread-divider";
      ud.textContent = "New messages";
      box.appendChild(ud);
    }

    if (m.kind === "system") {
      const sysRow = document.createElement("div");
      sysRow.className = "msg-bubble-row sys";
      sysRow.textContent = m.text;
      box.appendChild(sysRow);
      continue;
    }

    const own = Boolean(currentUser && m.sender_id === currentUser.id);
    const isGroup = Boolean(conv && conv.type === "group");
    const prevSame = isSmartGrouped(list[idx - 1], m);
    const nextSame = isSmartGrouped(m, list[idx + 1]);
    const grpPos = !prevSame && !nextSame ? "single" : (!prevSame && nextSame ? "first" : (prevSame && nextSame ? "mid" : "last"));
    const isFirstInGroup = grpPos === "single" || grpPos === "first";
    const isLastInGroup = grpPos === "single" || grpPos === "last";

    const stackRow = document.createElement("div");
    stackRow.className = `msg-stack-row ${own ? "own" : ""} ${isFirstInGroup ? "grp-start" : ""}`;

    if (!own) {
      const avSlot = document.createElement("div");
      avSlot.className = "msg-avatar-slot";
      if (isLastInGroup && !m.blocked_sender) {
        const av = document.createElement("span");
        av.className = "avatar-circle sm";
        applyAvatarEl(av, {
          avatar_data: m.sender_avatar_data,
          avatar_color: m.sender_avatar_color,
          display_name: m.sender_display_label || m.sender_display_name || m.sender_username,
        });
        avSlot.appendChild(av);
      }
      stackRow.appendChild(avSlot);
    }

    const stackCol = document.createElement("div");
    stackCol.className = "msg-stack-col";

    if (isGroup && !own && isFirstInGroup && !m.blocked_sender) {
      const who = document.createElement("div");
      who.className = "msg-sender-name";
      who.style.color = senderColor(m.sender_id);
      who.textContent = m.sender_display_label || m.sender_display_name || m.sender_username || "user";
      stackCol.appendChild(who);
    }

    const row = document.createElement("div");
    row.className = `msg-bubble-row ${own ? "own" : ""} grp-${grpPos}${m.kind === "sticker" && !m.deleted ? " kind-sticker" : ""}`;
    if (m.id) row.dataset.msgId = String(m.id);

    if (m.blocked_sender && !m._revealed) {
      const colBtn = document.createElement("button");
      colBtn.type = "button";
      colBtn.className = "blocked-msg-collapse";
      colBtn.textContent = "Blocked user message, tap to show";
      colBtn.onclick = () => { m._revealed = true; renderMessages(convId); };
      row.appendChild(colBtn);
      stackCol.appendChild(row);
      stackRow.appendChild(stackCol);
      box.appendChild(stackRow);
      continue;
    }

    if (m.deleted) {
      const body = document.createElement("div");
      body.className = "msg-unsent-pill";
      const whoUnsent = (own ? "You" : (m.sender_display_label || m.sender_display_name || m.sender_username || "Someone"));
      body.textContent = `${whoUnsent} unsent a message`;
      row.appendChild(body);
    } else {
      if (m.id) {
        // Hover/focus quick reaction bar
        const hBar = document.createElement("div");
        hBar.className = "msg-hover-bar";
        for (const em of ALLOWED_REACTIONS) {
          const rb = document.createElement("button");
          rb.type = "button";
          rb.className = "msg-hover-react-btn";
          rb.textContent = em;
          rb.setAttribute("aria-label", `React ${em}`);
          rb.onclick = (e) => {
            e.stopPropagation();
            toggleReactionOnMessage(m, em);
          };
          hBar.appendChild(rb);
        }
        const plusR = document.createElement("button");
        plusR.type = "button";
        plusR.className = "msg-hover-react-btn";
        plusR.textContent = "+";
        plusR.setAttribute("aria-label", "More reactions");
        plusR.onclick = (e) => {
          e.stopPropagation();
          const rect = plusR.getBoundingClientRect();
          openReactEmojiPopover(rect.left, rect.bottom + 6, m);
        };
        hBar.appendChild(plusR);
        row.appendChild(hBar);

        const chev = document.createElement("button");
        chev.type = "button";
        chev.className = "msg-chevron";
        chev.setAttribute("aria-label", "Message actions");
        chev.textContent = "▾";
        chev.onclick = (e) => {
          e.stopPropagation();
          const rect = chev.getBoundingClientRect();
          openMsgActionMenu(rect.left - 120, rect.bottom + 4, m);
        };
        row.appendChild(chev);

        // Double-click / double-tap quick heart reaction
        row.addEventListener("dblclick", (e) => {
          if (e.target.closest("button, a")) return;
          toggleReactionOnMessage(m, "❤️");
        });

        // Long-press & swipe-right-to-reply on touch
        let lpTimer = null;
        let touchX0 = 0;
        let lastTapAt = 0;
        row.addEventListener("touchstart", (e) => {
          touchX0 = e.touches[0].clientX;
          lpTimer = setTimeout(() => {
            openMsgActionMenu(e.touches[0].clientX, e.touches[0].clientY, m);
          }, 500);
        }, { passive: true });
        row.addEventListener("touchmove", (e) => {
          if (Math.abs(e.touches[0].clientX - touchX0) > 12) clearTimeout(lpTimer);
        }, { passive: true });
        row.addEventListener("touchend", (e) => {
          clearTimeout(lpTimer);
          const dx = e.changedTouches[0].clientX - touchX0;
          if (dx > 60) {
            setReplyTarget(m);
            return;
          }
          const nowTap = Date.now();
          if (Math.abs(dx) < 10 && nowTap - lastTapAt < 280) {
            toggleReactionOnMessage(m, "❤️");
            lastTapAt = 0;
          } else {
            lastTapAt = nowTap;
          }
        }, { passive: true });
      }

      if (m.forwarded) {
        const fwdTag = document.createElement("div");
        fwdTag.className = "msg-forwarded-tag";
        fwdTag.textContent = "↪ Forwarded";
        row.appendChild(fwdTag);
      }

      if (m.reply_preview) {
        const qBox = document.createElement("div");
        qBox.className = "reply-quote-box";
        const qs = document.createElement("span");
        qs.className = "reply-quote-sender";
        qs.textContent = m.reply_preview.sender || "user";
        const qt = document.createElement("span");
        qt.className = "reply-quote-snippet";
        qt.textContent = m.reply_preview.deleted ? "This message was deleted" : m.reply_preview.text;
        qBox.append(qs, qt);
        qBox.onclick = () => {
          const orig = box.querySelector(`[data-msg-id="${m.reply_preview.id}"]`);
          if (orig) {
            orig.scrollIntoView({ behavior: "smooth", block: "center" });
            orig.classList.add("msg-highlight");
            setTimeout(() => orig.classList.remove("msg-highlight"), 1500);
          }
        };
        row.appendChild(qBox);
      }

      if (photoGridGroup) {
        if (richMedia) richMedia.renderPhotoGridBubble(row, photoGridGroup, convId, attachments);
        else ensureRichMedia().then((rm) => { if (rm && activeConvId === convId) renderMessages(convId); });
      } else if (m.kind === "file" || m._upload) {
        attachments?.renderAttachmentBubble(row, m, convId);
      } else if (m.kind === "sticker") {
        if (richMedia) richMedia.renderStickerBubble(row, m);
        else ensureRichMedia().then((rm) => { if (rm && activeConvId === convId) renderMessages(convId); });
      } else if (m.kind === "gif") {
        if (richMedia) richMedia.renderGifBubble(row, m);
        else ensureRichMedia().then((rm) => { if (rm && activeConvId === convId) renderMessages(convId); });
      } else if (m.kind === "poll") {
        if (richMedia) richMedia.renderPollCard(row, m);
        else ensureRichMedia().then((rm) => { if (rm && activeConvId === convId) renderMessages(convId); });
      } else if (m.kind === "location") {
        if (richMedia) richMedia.renderLocationCard(row, m);
        else ensureRichMedia().then((rm) => { if (rm && activeConvId === convId) renderMessages(convId); });
      } else if (m.kind === "call") {
        if (calling) calling.renderCallCard(row, m);
        else ensureCalling().then((cal) => { if (cal && activeConvId === convId) renderMessages(convId); });
      } else {
        const body = document.createElement("div");
        if (m.metadata && (m.metadata.story_reply || m.metadata.note_reply)) {
          if (ephemeral) ephemeral.renderSocialReplyChip(row, m);
          else ensureEphemeral().then((ep) => { if (ep && activeConvId === convId) renderMessages(convId); });
        }
        if (groupsOrg) groupsOrg.renderTextWithMentions(body, m.text, m.mentions, currentUser);
        else body.textContent = m.text;
        row.appendChild(body);
        if (!m.e2ee && m.text && /https?:\/\//i.test(m.text)) {
          if (richMedia) richMedia.maybeAttachLinkPreview(row, m.text);
          else ensureRichMedia().then((rm) => { if (rm && activeConvId === convId) renderMessages(convId); });
        }
      }
    }

    const foot = document.createElement("div");
    foot.className = "bubble-footer";
    if (m.edited_at && !m.deleted) {
      const ed = document.createElement("span");
      ed.textContent = "Edited";
      ed.title = `Edited ${new Date(m.edited_at * 1000).toLocaleString()}`;
      foot.appendChild(ed);
    }
    const tSpan = document.createElement("span");
    tSpan.textContent = new Date((m.ts || Date.now() / 1000) * 1000).toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
    });
    foot.appendChild(tSpan);
    const seenReaders = m.id ? (seenByMsgId.get(Number(m.id)) || []) : [];
    if (own && !m.deleted && seenReaders.length === 0) {
      const st = m.tick || "sending";
      foot.appendChild(
        makeTickSvg(st, st === "failed" ? () => sendOptimisticMessage(convId, m.text, m.client_msg_id) : null)
      );
    }
    row.appendChild(foot);

    if (!m.deleted && m.reactions && m.reactions.counts && Object.keys(m.reactions.counts).length > 0) {
      const rRow = document.createElement("div");
      rRow.className = "reactions-row";
      for (const [emoji, cnt] of Object.entries(m.reactions.counts)) {
        const pill = document.createElement("button");
        pill.type = "button";
        pill.className = `reaction-pill ${m.reactions.mine === emoji ? "mine" : ""}`;
        pill.textContent = `${emoji} ${cnt}`;
        pill.title = "View reactions";
        pill.onclick = (e) => {
          e.stopPropagation();
          openReactionDetailsModal(m, emoji);
        };
        rRow.appendChild(pill);
      }
      row.appendChild(rRow);
    }
    stackCol.appendChild(row);
    if (seenReaders.length > 0) {
      const sRow = document.createElement("div");
      sRow.className = "msg-seen-row";
      for (const sr of seenReaders) {
        const av = document.createElement("span");
        av.className = "msg-seen-avatar";
        av.title = `Seen by ${sr.display_name || sr.username}`;
        applyAvatarEl(av, sr);
        sRow.appendChild(av);
      }
      stackCol.appendChild(sRow);
    }
    stackRow.appendChild(stackCol);
    box.appendChild(stackRow);
  }

  renderTypingIndicator(convId);
  if (preserveScroll) {
    box.scrollTop = box.scrollHeight - prevHeight + prevTop;
  } else if (nearBottom || list.length <= 40) {
    box.scrollTop = box.scrollHeight;
  }
}

function setInfoDrawerOpen(open) {
  infoDrawerOpen = Boolean(open && activeConvId !== null);
  const drawer = document.getElementById("conv-info-drawer");
  const toggleBtn = document.getElementById("conv-info-toggle-btn");
  if (drawer) drawer.hidden = !infoDrawerOpen;
  if (toggleBtn) toggleBtn.setAttribute("aria-expanded", String(infoDrawerOpen));
  if (infoDrawerOpen) renderInfoDrawer();
}

function renderInfoDrawer() {
  const c = conversations.find((x) => x.id === activeConvId);
  const body = document.getElementById("conv-info-drawer-body");
  if (!body) return;
  body.replaceChildren();
  if (!c) return;

  // 1. Profile / Group Header
  const head = document.createElement("div");
  head.style.cssText = "display:flex;flex-direction:column;align-items:center;text-align:center;gap:6px;padding:4px 0 8px;";
  const avWrap = document.createElement("div");
  avWrap.className = "avatar-wrap";
  const av = document.createElement("span");
  av.className = "avatar-circle lg";
  applyAvatarEl(av, c.type === "dm" && c.other_user ? c.other_user : c);
  avWrap.appendChild(av);
  if (c.type === "dm" && c.other_user && c.other_user.online) {
    const dot = document.createElement("span");
    dot.className = "avatar-online-dot";
    avWrap.appendChild(dot);
  }
  const titleEl = document.createElement("strong");
  titleEl.style.fontSize = "16px";
  titleEl.textContent = convDisplayName(c);
  const subEl = document.createElement("span");
  subEl.className = "muted";
  subEl.style.fontSize = "12px";
  if (c.type === "dm" && c.other_user) {
    subEl.textContent = c.other_user.online ? "Active now" : fmtLastSeen(c.other_user.last_seen_at);
  } else {
    subEl.textContent = `${c.member_count || 0} members`;
  }
  head.append(avWrap, titleEl, subEl);
  body.appendChild(head);

  // 2. Quick Actions (Profile / Mute / Search)
  const qa = document.createElement("div");
  qa.className = "info-quick-actions";

  const makeQuickAction = (icon, label, onClick) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "info-quick-btn";
    const circ = document.createElement("span");
    circ.className = "info-quick-circle";
    circ.textContent = icon;
    const lbl = document.createElement("span");
    lbl.textContent = label;
    btn.append(circ, lbl);
    btn.onclick = onClick;
    return btn;
  };

  qa.appendChild(
    makeQuickAction(c.type === "dm" ? "👤" : "👥", c.type === "dm" ? "Profile" : "Members", () => {
      if (c.type === "dm") openContactInfoModal(c);
      else openGroupInfoModal(c.id);
    })
  );

  const isMuted = c.muted_until !== null && c.muted_until !== undefined && (c.muted_until === 0 || c.muted_until > Date.now() / 1000);
  qa.appendChild(
    makeQuickAction(isMuted ? "🔔" : "🔕", isMuted ? "Unmute" : "Mute", async () => {
      const nextVal = isMuted ? null : 0;
      const r = await apiFetch(`/api/conversations/${c.id}/me`, {
        method: "PATCH",
        body: JSON.stringify({ muted_until: nextVal }),
      });
      if (r.ok) {
        c.muted_until = nextVal;
        toast(isMuted ? "Notifications unmuted" : "Conversation muted", "info");
        refreshConversations();
        renderInfoDrawer();
      }
    })
  );

  qa.appendChild(
    makeQuickAction("🔍", "Search", () => {
      const sb = document.getElementById("conv-search-bar");
      if (sb) {
        sb.hidden = false;
        document.getElementById("conv-search-input")?.focus();
      }
    })
  );
  body.appendChild(qa);

  // 3. Chat Customization (Themes, Quick Emoji, Nicknames/Members)
  const customSec = document.createElement("div");
  customSec.className = "info-section";
  const customTitle = document.createElement("div");
  customTitle.className = "info-section-title";
  customTitle.textContent = "Customize chat";
  customSec.appendChild(customTitle);

  const themeLbl = document.createElement("div");
  themeLbl.style.cssText = "font-size:12px;font-weight:600;";
  themeLbl.textContent = "Theme";
  const themeGrid = document.createElement("div");
  themeGrid.className = "theme-preset-grid";
  const activeThemeId = c.theme_id || "default_blue";
  for (const [tid, tMeta] of Object.entries(CHAT_THEMES)) {
    const tBtn = document.createElement("button");
    tBtn.type = "button";
    tBtn.className = `theme-preset-btn ${tid === activeThemeId ? "active" : ""}`;
    tBtn.dataset.themeChoice = tid;
    const dot = document.createElement("span");
    dot.className = "theme-swatch-dot";
    dot.style.background = tMeta.swatch;
    const name = document.createElement("span");
    name.textContent = tMeta.name;
    tBtn.append(dot, name);
    tBtn.onclick = async () => {
      const r = await apiFetch(`/api/conversations/${c.id}/theme`, {
        method: "PATCH",
        body: JSON.stringify({ theme_id: tid }),
      });
      if (r.ok) {
        const res = await r.json();
        c.theme_id = res.theme_id;
        c.quick_emoji = res.quick_emoji;
        applyChatTheme(c);
        renderInfoDrawer();
        toast(`Theme changed to ${tMeta.name}`, "success");
      } else {
        const err = await r.json().catch(() => ({}));
        toast(err.detail || "Could not update theme", "error");
      }
    };
    themeGrid.appendChild(tBtn);
  }
  customSec.append(themeLbl, themeGrid);

  const qeLbl = document.createElement("div");
  qeLbl.style.cssText = "font-size:12px;font-weight:600;margin-top:4px;";
  qeLbl.textContent = "Quick reaction";
  const qeGrid = document.createElement("div");
  qeGrid.className = "quick-emoji-grid";
  const activeEmoji = c.quick_emoji || "👍";
  for (const em of QUICK_EMOJI_CHOICES) {
    const qBtn = document.createElement("button");
    qBtn.type = "button";
    qBtn.className = `quick-emoji-choice ${em === activeEmoji ? "active" : ""}`;
    qBtn.textContent = em;
    qBtn.onclick = async () => {
      const r = await apiFetch(`/api/conversations/${c.id}/theme`, {
        method: "PATCH",
        body: JSON.stringify({ quick_emoji: em }),
      });
      if (r.ok) {
        const res = await r.json();
        c.theme_id = res.theme_id;
        c.quick_emoji = res.quick_emoji;
        syncComposerActionButtons();
        renderInfoDrawer();
        toast(`Quick emoji set to ${em}`, "success");
      } else {
        const err = await r.json().catch(() => ({}));
        toast(err.detail || "Could not update quick emoji", "error");
      }
    };
    qeGrid.appendChild(qBtn);
  }
  customSec.append(qeLbl, qeGrid);

  const nickBtn = document.createElement("button");
  nickBtn.type = "button";
  nickBtn.className = "btn btn-ghost";
  nickBtn.style.cssText = "justify-content:flex-start;padding:6px 8px;font-size:13px;";
  nickBtn.textContent = "✏️ Edit nicknames";
  nickBtn.onclick = () => {
    if (groupsOrg) groupsOrg.openNicknamesModal(c);
    else if (c.type === "dm") openContactInfoModal(c);
    else openGroupInfoModal(c.id);
  };
  customSec.appendChild(nickBtn);
  if (c.type === "group") {
    const grpSettingsBtn = document.createElement("button");
    grpSettingsBtn.type = "button";
    grpSettingsBtn.className = "btn btn-ghost";
    grpSettingsBtn.style.cssText = "justify-content:flex-start;padding:6px 8px;font-size:13px;";
    grpSettingsBtn.textContent = "👥 Group members & settings";
    grpSettingsBtn.onclick = () => openGroupInfoModal(c.id);
    customSec.appendChild(grpSettingsBtn);
  }
  body.appendChild(customSec);

  // 4. Media, Files & Links Gallery
  const mediaSec = document.createElement("div");
  mediaSec.className = "info-section";
  const mediaTitle = document.createElement("div");
  mediaTitle.className = "info-section-title";
  mediaTitle.textContent = "Media & files";
  const mediaSlot = document.createElement("div");
  mediaSec.append(mediaTitle, mediaSlot);
  if (attachments && typeof attachments.renderMediaDrawerSection === "function") {
    attachments.renderMediaDrawerSection(mediaSlot, c.id);
  }
  body.appendChild(mediaSec);

  // 5. Privacy & Support
  const privSec = document.createElement("div");
  privSec.className = "info-section";
  const privTitle = document.createElement("div");
  privTitle.className = "info-section-title";
  privTitle.textContent = "Privacy & support";
  privSec.appendChild(privTitle);

  const vanishBtn = document.createElement("button");
  vanishBtn.type = "button";
  vanishBtn.className = "btn btn-ghost";
  vanishBtn.style.cssText = "justify-content:space-between;padding:6px 8px;font-size:13px;";
  vanishBtn.textContent = "👻 Vanish & Disappearing";
  const vanishBadge = document.createElement("span");
  vanishBadge.className = "muted";
  vanishBadge.style.fontSize = "11px";
  vanishBadge.textContent = c.vanish_mode ? "Vanish ON" : (c.disappearing_sec ? ephemeral?.fmtDispLabel(c.disappearing_sec) || "On" : "Off");
  vanishBtn.appendChild(vanishBadge);
  vanishBtn.onclick = async () => {
    const ep = await ensureEphemeral();
    ep?.openEphemeralModal(c);
  };
  privSec.appendChild(vanishBtn);

  if (c.type === "dm" && c.other_user) {
    if (groupsOrg) {
      const friendWrap = document.createElement("div");
      friendWrap.style.cssText = "padding:4px 8px 6px;";
      friendWrap.appendChild(
        groupsOrg.createFriendActionControls(c.other_user.id, {
          compact: true,
          initialStatus: c.other_user.is_friend ? "friend" : undefined,
          onUpdated: () => {
            if (infoDrawerOpen) renderInfoDrawer();
            updateConvHeader();
          },
        })
      );
      privSec.appendChild(friendWrap);
    }

    const verifyBtn = document.createElement("button");
    verifyBtn.type = "button";
    verifyBtn.className = "btn btn-ghost";
    verifyBtn.style.cssText = "justify-content:flex-start;padding:6px 8px;font-size:13px;";
    verifyBtn.textContent = "🔒 Verify end-to-end encryption";
    verifyBtn.onclick = () => openContactInfoModal(c);
    privSec.appendChild(verifyBtn);

    const blockBtn = document.createElement("button");
    blockBtn.type = "button";
    blockBtn.className = "btn btn-ghost";
    blockBtn.style.cssText = "justify-content:flex-start;padding:6px 8px;font-size:13px;color:var(--danger);";
    const blocked = Boolean(c.other_user.is_blocked_by_me);
    blockBtn.textContent = blocked ? "🔓 Unblock user" : "🚫 Block user";
    blockBtn.onclick = async () => {
      if (blocked) {
        await apiFetch(`/api/blocks/${c.other_user.id}`, { method: "DELETE" });
        toast("User unblocked", "info");
      } else {
        await apiFetch("/api/blocks", { method: "POST", body: JSON.stringify({ user_id: c.other_user.id }) });
        toast("User blocked", "info");
      }
      await refreshConversations();
      updateConvHeader();
      renderInfoDrawer();
    };
    privSec.appendChild(blockBtn);

    const restrictBtn = document.createElement("button");
    restrictBtn.type = "button";
    restrictBtn.className = "btn btn-ghost";
    restrictBtn.style.cssText = "justify-content:flex-start;padding:6px 8px;font-size:13px;";
    const restricted = Boolean(c.other_user.is_restricted_by_me);
    restrictBtn.textContent = restricted ? "🟢 Unrestrict user" : "🔕 Restrict user";
    restrictBtn.onclick = async () => {
      if (groupsOrg) {
        await groupsOrg.setRelationship(c.other_user.id, restricted ? "unrestrict" : "restrict");
        toast(restricted ? "User unrestricted" : "User restricted", "info");
        updateConvHeader();
        renderInfoDrawer();
      }
    };
    privSec.appendChild(restrictBtn);
  }

  const reportBtn = document.createElement("button");
  reportBtn.type = "button";
  reportBtn.className = "btn btn-ghost";
  reportBtn.style.cssText = "justify-content:flex-start;padding:6px 8px;font-size:13px;color:var(--danger);";
  reportBtn.textContent = "🚩 Report";
  reportBtn.onclick = () => {
    groupsOrg?.openReportModal({
      targetUserId: c.type === "dm" && c.other_user ? c.other_user.id : null,
      conversationId: c.id,
      label: convDisplayName(c),
    });
  };
  privSec.appendChild(reportBtn);

  const delThreadBtn = document.createElement("button");
  delThreadBtn.type = "button";
  delThreadBtn.className = "btn btn-ghost";
  delThreadBtn.style.cssText = "justify-content:flex-start;padding:6px 8px;font-size:13px;color:var(--danger);";
  delThreadBtn.textContent = "🗑️ Delete thread (for you)";
  delThreadBtn.onclick = () => {
    if (confirm("Delete this conversation history for yourself? Other participants will still keep it.")) {
      groupsOrg?.deleteThreadForMe(c.id);
    }
  };
  privSec.appendChild(delThreadBtn);
  body.appendChild(privSec);
}

async function openConversation(convId) {
  // Save previous draft and stop typing in previous conversation
  const input = document.getElementById("conv-input");
  if (activeConvId !== null && activeConvId !== convId) {
    emitTypingStop();
    const prevConv = conversations.find((x) => x.id === activeConvId);
    if (prevConv && prevConv.vanish_mode && ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: "vanish:clear", conversation_id: activeConvId }));
    }
    try { localStorage.setItem(DRAFT_PREFIX + activeConvId, input.value); } catch {}
  }

  activeConvId = convId;
  pinnedCycleIdx = 0;
  try {
    input.value = localStorage.getItem(DRAFT_PREFIX + convId) || "";
    autoResizeTextarea(input);
  } catch {}
  syncComposerActionButtons();

  if (window.innerWidth <= 1024 && infoDrawerOpen) {
    setInfoDrawerOpen(false);
  }
  showDetailPane("conv");
  updateConvHeader();
  renderPinnedBar();
  renderTypingIndicator(convId);
  if (infoDrawerOpen) renderInfoDrawer();
  renderChatList();

  const box = document.getElementById("conv-messages");
  if (!convMessages.has(convId)) {
    const cached = currentUser ? await localdb.getMessages(currentUser.id, convId, 40) : [];
    if (cached.length > 0) {
      convMessages.set(convId, cached);
      renderMessages(convId);
    } else {
      box.replaceChildren();
      for (let i = 0; i < 3; i++) {
        const sk = document.createElement("div");
        sk.className = "skeleton";
        sk.style.cssText = `width:${45 + i * 12}%;height:34px;margin-bottom:8px;`;
        box.appendChild(sk);
      }
    }
    const resp = await apiFetch(`/v1/conversations/${convId}/messages?limit=40`);
    if (resp.ok) {
      const rows = await resp.json(); // newest first
      convHasMore.set(convId, rows.length === 40);
      const ordered = rows.reverse();
      const conv = conversations.find((x) => x.id === convId);
      const peerId = conv && conv.type === "dm" && conv.other_user ? conv.other_user.id : null;
      const decrypted = [];
      for (const r of ordered) {
        decrypted.push(r.e2ee && peerId && e2ee ? await e2ee.decryptDmMessage(convId, peerId, r) : r);
      }
      const pendingLocal = (convMessages.get(convId) || []).filter(
        (m) => m.id === null && m.client_msg_id && outbox.has(m.client_msg_id)
      );
      const seenCmids = new Set(decrypted.map((m) => m.client_msg_id).filter(Boolean));
      for (const pm of pendingLocal) {
        if (!seenCmids.has(pm.client_msg_id)) decrypted.push(pm);
      }
      convMessages.set(convId, decrypted);
      if (currentUser) localdb.putMessages(currentUser.id, convId, ordered);
    }
  }
  renderMessages(convId);

  let convObj = conversations.find((x) => x.id === convId);
  if (!convObj && groupsOrg) {
    convObj = groupsOrg.getMessageRequests().find((x) => x.id === convId);
  }
  const msgs = convMessages.get(convId) || [];
  let lastId = 0;
  for (let i = msgs.length - 1; i >= 0; i--) {
    if (msgs[i].id) { lastId = Number(msgs[i].id); break; }
  }
  if (lastId > 0 && !(convObj && convObj.is_request)) {
    markConversationRead(convId, lastId);
  }
  input.focus();
}

async function loadOlderMessages(convId) {
  if (loadingOlder || !convHasMore.get(convId)) return;
  const list = convMessages.get(convId) || [];
  const oldestServer = list.find((m) => m.id !== null && m.id !== undefined);
  if (!oldestServer) return;
  loadingOlder = true;
  try {
    const resp = await apiFetch(`/v1/conversations/${convId}/messages?before_id=${oldestServer.id}&limit=40`);
    if (resp.ok) {
      const older = await resp.json();
      convHasMore.set(convId, older.length === 40);
      if (older.length > 0) {
        const ordered = older.reverse();
        const conv = conversations.find((x) => x.id === convId);
        const peerId = conv && conv.type === "dm" && conv.other_user ? conv.other_user.id : null;
        const decrypted = [];
        for (const r of ordered) {
          decrypted.push(r.e2ee && peerId && e2ee ? await e2ee.decryptDmMessage(convId, peerId, r) : r);
        }
        const cur = convMessages.get(convId) || [];
        const existingIds = new Set(cur.map((m) => m.id).filter(Boolean));
        const uniqueOlder = decrypted.filter((m) => !existingIds.has(m.id));
        convMessages.set(convId, [...uniqueOlder, ...cur]);
        if (currentUser) localdb.putMessages(currentUser.id, convId, ordered);
        if (activeConvId === convId) renderMessages(convId, true);
      }
    }
  } finally {
    loadingOlder = false;
  }
}

async function markConversationRead(convId, upToId) {
  const conv = conversations.find((c) => c.id === convId);
  if (conv) {
    conv.unread_count = 0;
    conv.last_read_message_id = Math.max(Number(conv.last_read_message_id || 0), upToId);
    renderChatList();
    updateTabUnreadTitle();
  }
  try {
    await apiFetch(`/v1/conversations/${convId}/read`, {
      method: "POST",
      body: JSON.stringify({ last_read_message_id: upToId }),
    });
  } catch {}
}

async function toggleReactionOnMessage(msg, emoji) {
  if (!msg || !msg.id) return;
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: "reaction:toggle", message_id: msg.id, emoji }));
    return;
  }
  try {
    const r = await apiFetch(`/v1/messages/${msg.id}/reactions`, {
      method: "POST",
      body: JSON.stringify({ emoji }),
    });
    if (r.ok) {
      msg.reactions = await r.json();
      if (activeConvId === msg.conversation_id) renderMessages(msg.conversation_id);
    }
  } catch {}
}

function openReactEmojiPopover(x, y, msg) {
  const pop = document.getElementById("react-emoji-popover");
  if (!pop) return;
  reactPopoverTargetMsg = msg;
  pop.replaceChildren();
  for (const em of FULL_REACTION_EMOJIS) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "emoji-btn";
    b.textContent = em;
    b.onclick = () => {
      pop.hidden = true;
      if (reactPopoverTargetMsg) toggleReactionOnMessage(reactPopoverTargetMsg, em);
    };
    pop.appendChild(b);
  }
  pop.style.left = `${Math.max(8, Math.min(x - 100, window.innerWidth - 290))}px`;
  pop.style.top = `${Math.max(8, Math.min(y, window.innerHeight - 220))}px`;
  pop.hidden = false;
}

function openReactionDetailsModal(msg, focusEmoji = null) {
  const modal = document.getElementById("reaction-details-modal");
  const body = document.getElementById("rdet-body");
  if (!modal || !body) return;
  body.replaceChildren();
  const details = (msg.reactions && Array.isArray(msg.reactions.details)) ? msg.reactions.details : [];
  if (details.length === 0) {
    const p = document.createElement("div");
    p.className = "muted";
    p.textContent = focusEmoji
      ? `Tap ${focusEmoji} below to toggle your reaction.`
      : "No reaction details available.";
    body.appendChild(p);
  } else {
    for (const d of details) {
      const row = document.createElement("div");
      row.className = "session-row";
      const left = document.createElement("div");
      left.style.cssText = "display:flex;align-items:center;gap:8px;";
      const av = document.createElement("span");
      av.className = "avatar-circle sm";
      applyAvatarEl(av, d);
      const nm = document.createElement("strong");
      nm.textContent = d.display_name || d.username || "User";
      if (currentUser && Number(d.user_id) === Number(currentUser.id)) {
        nm.textContent += " (Tap to remove)";
      }
      left.append(av, nm);
      const em = document.createElement("span");
      em.style.fontSize = "18px";
      em.textContent = d.emoji;
      row.append(left, em);
      if (currentUser && Number(d.user_id) === Number(currentUser.id)) {
        row.style.cursor = "pointer";
        row.onclick = () => {
          modal.hidden = true;
          toggleReactionOnMessage(msg, d.emoji);
        };
      }
      body.appendChild(row);
    }
  }
  if (focusEmoji) {
    const toggleBtn = document.createElement("button");
    toggleBtn.type = "button";
    toggleBtn.className = "btn btn-ghost";
    toggleBtn.textContent = msg.reactions?.mine === focusEmoji ? `Remove ${focusEmoji}` : `React with ${focusEmoji}`;
    toggleBtn.onclick = () => {
      modal.hidden = true;
      toggleReactionOnMessage(msg, focusEmoji);
    };
    body.appendChild(toggleBtn);
  }
  modal.hidden = false;
}

async function togglePinOnMessage(msg) {
  if (!msg || !msg.id) return;
  const cid = msg.conversation_id;
  const conv = conversations.find((c) => c.id === cid);
  const pins = (conv && Array.isArray(conv.pinned_messages)) ? conv.pinned_messages : [];
  const currentlyPinned = pins.some((p) => Number(p.id) === Number(msg.id)) || Boolean(msg.pinned_at);

  if (currentlyPinned) {
    const prevPins = pins.slice();
    const prevPinnedAt = msg.pinned_at;
    if (conv) conv.pinned_messages = pins.filter((p) => Number(p.id) !== Number(msg.id));
    msg.pinned_at = null;
    if (activeConvId === cid) renderPinnedBar();
    showToast("Message unpinned", {
      type: "info",
      duration: 5000,
      actionLabel: "Undo",
      onAction: () => {
        if (conv) conv.pinned_messages = prevPins;
        msg.pinned_at = prevPinnedAt || Math.floor(Date.now() / 1000);
        if (activeConvId === cid) renderPinnedBar();
        showToast("Pin restored", { type: "success" });
      },
      onExpire: async () => {
        const r = await apiFetch(`/v1/conversations/${cid}/pins/${msg.id}`, { method: "DELETE" });
        if (r.ok) {
          const res = await r.json();
          if (conv) conv.pinned_messages = res.pinned_messages || [];
          if (activeConvId === cid) renderPinnedBar();
        } else {
          if (conv) conv.pinned_messages = prevPins;
          msg.pinned_at = prevPinnedAt;
          if (activeConvId === cid) renderPinnedBar();
          showToast("Could not unpin message", { type: "error" });
        }
      },
    });
    return;
  }

  const r = await apiFetch(`/v1/conversations/${cid}/pins/${msg.id}`, { method: "POST" });
  if (r.ok) {
    const res = await r.json();
    if (conv) conv.pinned_messages = res.pinned_messages || [];
    msg.pinned_at = res.pinned ? res.pinned_at : null;
    if (activeConvId === cid) renderPinnedBar();
    showToast("Message pinned", { type: "success" });
  } else {
    const err = await r.json().catch(() => ({}));
    showToast(err.detail || "Could not update pin", { type: "error" });
  }
}

function openForwardModal(msg) {
  const modal = document.getElementById("forward-modal");
  const searchEl = document.getElementById("forward-search");
  const listEl = document.getElementById("forward-targets");
  const submitBtn = document.getElementById("forward-submit");
  if (!modal || !searchEl || !listEl || !submitBtn) return;
  forwardTargetMsg = msg;
  const selectedIds = new Set();
  searchEl.value = "";

  const syncBtn = () => {
    submitBtn.disabled = selectedIds.size === 0;
    submitBtn.textContent = selectedIds.size > 0 ? `Forward (${selectedIds.size})` : "Forward";
  };

  const renderTargets = () => {
    listEl.replaceChildren();
    const q = searchEl.value.trim().toLowerCase();
    for (const c of conversations) {
      const name = convDisplayName(c);
      if (q && !name.toLowerCase().includes(q)) continue;
      const lbl = document.createElement("label");
      lbl.className = "fwd-target-row";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = selectedIds.has(c.id);
      cb.onchange = () => {
        if (cb.checked) selectedIds.add(c.id);
        else selectedIds.delete(c.id);
        syncBtn();
      };
      const av = document.createElement("span");
      av.className = "avatar-circle sm";
      applyAvatarEl(av, c.type === "dm" && c.other_user ? c.other_user : c);
      const info = document.createElement("span");
      info.style.cssText = "flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;";
      info.textContent = name;
      lbl.append(cb, av, info);
      listEl.appendChild(lbl);
    }
  };

  searchEl.oninput = renderTargets;
  submitBtn.onclick = async () => {
    if (!forwardTargetMsg || selectedIds.size === 0) return;
    submitBtn.disabled = true;
    const targets = Array.from(selectedIds);
    const clientMsgIds = {};
    const envelopes = {};
    const plainText = forwardTargetMsg.e2ee && !forwardTargetMsg._decryptFailed ? forwardTargetMsg.text : null;

    for (const tCid of targets) {
      const cmid = uuidv4();
      clientMsgIds[tCid] = cmid;
      const targetConv = conversations.find((x) => x.id === tCid);
      const peerId = targetConv && targetConv.type === "dm" && targetConv.other_user ? targetConv.other_user.id : null;
      if (targetConv && targetConv.type === "dm" && peerId && e2ee && e2ee.getIdentity() && forwardTargetMsg.kind !== "file") {
        try {
          const env = await e2ee.encryptDmMessage(tCid, peerId, cmid, forwardTargetMsg.text || "", null);
          if (env) envelopes[tCid] = env;
        } catch {}
      }
    }

    const r = await apiFetch(`/v1/messages/${forwardTargetMsg.id}/forward`, {
      method: "POST",
      body: JSON.stringify({
        target_conversation_ids: targets,
        client_msg_ids: clientMsgIds,
        envelopes,
        plaintext: plainText,
      }),
    });
    submitBtn.disabled = false;
    if (r.ok) {
      modal.hidden = true;
      toast(`Forwarded to ${targets.length} chat${targets.length > 1 ? "s" : ""}`, "success");
      refreshConversations();
    } else {
      const err = await r.json().catch(() => ({}));
      toast(err.detail || "Forward failed", "error");
    }
  };

  renderTargets();
  syncBtn();
  modal.hidden = false;
  searchEl.focus();
}

function setReplyTarget(msg) {
  cancelEditMode();
  replyToMsg = msg;
  document.getElementById("reply-bar-sender").textContent = `Replying to ${msg.sender_display_name || msg.sender_username || "user"}`;
  document.getElementById("reply-bar-text").textContent = msg.text.slice(0, 100);
  document.getElementById("reply-bar").hidden = false;
  document.getElementById("conv-input").focus();
}

function clearReplyTarget() {
  replyToMsg = null;
  document.getElementById("reply-bar").hidden = true;
}

function startEditMode(msg) {
  clearReplyTarget();
  editingMsg = msg;
  document.getElementById("edit-bar-text").textContent = msg.text;
  document.getElementById("edit-bar").hidden = false;
  const inp = document.getElementById("conv-input");
  inp.value = msg.text;
  autoResizeTextarea(inp);
  syncComposerActionButtons();
  inp.focus();
}

function cancelEditMode() {
  if (!editingMsg) return;
  editingMsg = null;
  document.getElementById("edit-bar").hidden = true;
  const inp = document.getElementById("conv-input");
  inp.value = "";
  autoResizeTextarea(inp);
  syncComposerActionButtons();
}

function openMsgActionMenu(x, y, msg) {
  msgMenuTarget = msg;
  const menu = document.getElementById("msg-ctx-menu");
  const reactBar = document.getElementById("msg-react-bar");
  reactBar.replaceChildren();
  for (const em of ALLOWED_REACTIONS) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "emoji-btn";
    b.textContent = em;
    b.onclick = () => {
      menu.hidden = true;
      toggleReactionOnMessage(msg, em);
    };
    reactBar.appendChild(b);
  }
  const moreBtn = document.createElement("button");
  moreBtn.type = "button";
  moreBtn.className = "emoji-btn";
  moreBtn.textContent = "+";
  moreBtn.title = "More emojis";
  moreBtn.onclick = (e) => {
    e.stopPropagation();
    const rect = menu.getBoundingClientRect();
    menu.hidden = true;
    openReactEmojiPopover(rect.left, rect.top, msg);
  };
  reactBar.appendChild(moreBtn);

  const own = currentUser && msg.sender_id === currentUser.id;
  const infoBtn = menu.querySelector('[data-mact="info"]');
  const editBtn = menu.querySelector('[data-mact="edit"]');
  const reportBtn = menu.querySelector('[data-mact="report"]');
  const pinBtn = menu.querySelector('[data-mact="pin"]');
  const conv = conversations.find((c) => c.id === msg.conversation_id);
  const isPinned = Boolean(
    msg.pinned_at || (conv && Array.isArray(conv.pinned_messages) && conv.pinned_messages.some((p) => Number(p.id) === Number(msg.id)))
  );
  if (pinBtn) pinBtn.textContent = isPinned ? "Unpin" : "Pin";
  infoBtn.hidden = !own;
  reportBtn.hidden = own;
  editBtn.hidden = !own || msg.kind !== "text";
  const expired = (Date.now() / 1000 - msg.ts) > 15 * 60;
  editBtn.disabled = expired;
  editBtn.title = expired ? "Edit time is over (15 min limit)" : "";

  menu.style.left = `${Math.max(8, Math.min(x, window.innerWidth - 210))}px`;
  menu.style.top = `${Math.max(8, Math.min(y, window.innerHeight - 280))}px`;
  menu.hidden = false;
}

function openDeleteModal(msg) {
  deleteTargetMsg = msg;
  const own = currentUser && msg.sender_id === currentUser.id;
  const isAdminOrMod = currentUser && (currentUser.role === "admin" || currentUser.role === "moderator");
  const withinWin = (Date.now() / 1000 - msg.ts) <= 60 * 60;
  document.getElementById("del-for-all-btn").hidden = !(isAdminOrMod || (own && withinWin));
  document.getElementById("delete-msg-modal").hidden = false;
}

async function openMessageInfo(msg) {
  const modal = document.getElementById("msg-info-modal");
  const body = document.getElementById("msg-info-body");
  body.replaceChildren();
  const loading = document.createElement("div");
  loading.className = "muted";
  loading.textContent = "Loading...";
  body.appendChild(loading);
  modal.hidden = false;

  const resp = await apiFetch(`/api/messages/${msg.id}/info`);
  body.replaceChildren();
  if (!resp.ok) {
    const err = document.createElement("div");
    err.className = "error-text";
    err.textContent = "Could not load message info.";
    body.appendChild(err);
    return;
  }
  const info = await resp.json();
  const fmt = (ts) => (ts ? new Date(ts * 1000).toLocaleString() : "Pending");
  const addLine = (lbl, val) => {
    const r = document.createElement("div");
    r.className = "session-row";
    const s = document.createElement("strong");
    s.textContent = lbl;
    const v = document.createElement("span");
    v.textContent = val;
    r.append(s, v);
    body.appendChild(r);
  };
  addLine("Sent", fmt(info.sent_at));
  if (info.type === "dm") {
    addLine("Delivered", fmt(info.delivered_at));
    addLine("Read", fmt(info.read_at));
  } else {
    for (const m of info.members || []) {
      addLine(m.display_name || m.username, `D: ${fmt(m.delivered_at)} · R: ${fmt(m.read_at)}`);
    }
  }
}

async function sendOptimisticMessage(convId, text, existingCmid = null, extraOpts = {}) {
  const cmid = existingCmid || uuidv4();
  const replyId = extraOpts.replyToId ?? (replyToMsg ? replyToMsg.id : null);
  const replyPrev = extraOpts.replyPreview ?? (replyToMsg
    ? { id: replyToMsg.id, sender: replyToMsg.sender_display_name || replyToMsg.sender_username, text: (replyToMsg.text || "").slice(0, 100), deleted: false }
    : null);
  const fwdFromId = extraOpts.forwardedFromId || null;
  clearReplyTarget();

  const conv = conversations.find((x) => x.id === convId);
  const peerId = conv && conv.type === "dm" && conv.other_user ? conv.other_user.id : null;
  let envelope = null;
  if (conv && conv.type === "dm" && peerId && e2ee && e2ee.getIdentity()) {
    try {
      envelope = await e2ee.encryptDmMessage(convId, peerId, cmid, text, replyPrev);
    } catch (err) {
      if (err && err.message === "KEY_CHANGED") {
        toast("Peer security code changed. Accept the new key before sending.", "warning");
        updateConvHeader();
        return;
      }
      toast("Encryption failed. Message not sent.", "error");
      return;
    }
  }

  const nowTs = Math.floor(Date.now() / 1000);
  const mentions = (!envelope && groupsOrg) ? groupsOrg.extractMentionsForSend(convId, text) : [];
  const msgObj = {
    id: null,
    conversation_id: convId,
    sender_id: currentUser.id,
    sender_username: currentUser.username,
    sender_display_name: currentUser.display_name,
    client_msg_id: cmid,
    kind: "text",
    e2ee: Boolean(envelope),
    envelope,
    text,
    content: text,
    mentions,
    reply_to_id: replyId,
    reply_preview: replyPrev,
    forwarded: Boolean(fwdFromId),
    forwarded_from_id: fwdFromId,
    ts: nowTs,
    tick: "sending",
  };
  const list = convMessages.get(convId) || [];
  const existingItem = list.find((m) => m.client_msg_id === cmid);
  if (!existingItem) {
    list.push(msgObj);
    convMessages.set(convId, list);
  } else {
    existingItem.tick = "sending";
  }

  const outboxEntry = {
    client_msg_id: cmid,
    convId,
    text,
    envelope,
    mentions,
    reply_to: replyId,
    forwarded_from_id: fwdFromId,
    created_at: Date.now(),
  };
  outbox.set(cmid, outboxEntry);
  if (currentUser) {
    localdb.putMessage(currentUser.id, existingItem || msgObj);
    localdb.putOutbox(currentUser.id, outboxEntry);
  }
  if (activeConvId === convId) renderMessages(convId);

  if (ws && ws.readyState === WebSocket.OPEN) {
    if (envelope) {
      const crc = crc32Bytes(new TextEncoder().encode(envelope.ct));
      ws.send(JSON.stringify({
        type: "message:send",
        conversation_id: convId,
        client_msg_id: cmid,
        content: null,
        envelope,
        crc,
        attachments: [],
        reply_to_id: replyId,
        forwarded_from_id: fwdFromId,
      }));
    } else {
      ws.send(JSON.stringify({
        type: "message:send",
        conversation_id: convId,
        client_msg_id: cmid,
        type_kind: "text",
        content: text,
        mentions,
        attachments: [],
        reply_to_id: replyId,
        forwarded_from_id: fwdFromId,
      }));
    }
  } else {
    showToast("Offline — message queued and will send when connected.", { type: "warning", duration: 4000 });
  }
}

function flushOutbox() {
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  for (const [cmid, entry] of outbox.entries()) {
    if (entry.envelope) {
      const crc = crc32Bytes(new TextEncoder().encode(entry.envelope.ct));
      ws.send(JSON.stringify({
        type: "message:send",
        conversation_id: entry.convId,
        client_msg_id: cmid,
        envelope: entry.envelope,
        crc,
        attachments: [],
        reply_to_id: entry.reply_to || null,
        forwarded_from_id: entry.forwarded_from_id || null,
      }));
    } else {
      ws.send(JSON.stringify({
        type: "message:send",
        conversation_id: entry.convId,
        client_msg_id: cmid,
        type_kind: "text",
        content: entry.text,
        mentions: entry.mentions || [],
        attachments: [],
        reply_to_id: entry.reply_to || null,
        forwarded_from_id: entry.forwarded_from_id || null,
      }));
    }
  }
}

function connectChatWs() {
  if (!sessionToken) return;
  if (reconnectTimer) clearTimeout(reconnectTimer);
  if (ws) { try { ws.close(); } catch {} }
  const dot = document.getElementById("ws-conn-dot");
  dot.classList.remove("online");

  ws = new WebSocket(wsUrl("/ws"));
  ws.onopen = () => {
    const rawDev = privacySync?.getDeviceId?.() ?? localStorage.getItem("netchat_device_id");
    const devId = rawDev && /^\d+$/.test(String(rawDev)) ? Number(rawDev) : null;
    ws.send(JSON.stringify({ type: "auth", token: sessionToken, protocol: "v2", ...(devId ? { device_id: devId } : {}) }));
  };
  ws.onclose = () => {
    dot.classList.remove("online");
    if (sessionToken) {
      reconnectTimer = setTimeout(connectChatWs, 3000);
    }
  };
  ws.onmessage = async (ev) => {
    let msg;
    try { msg = JSON.parse(ev.data); } catch { return; }
    if (msg.type === "ping") {
      ws.send(JSON.stringify({ type: "pong", id: msg.id }));
      return;
    }
    if (msg.type === "key_changed") {
      await e2ee?.handleKeyChangedEvent(msg);
      if (activeConvId === msg.conversation_id) updateConvHeader();
      refreshConversations();
      return;
    }
    if (msg.type === "file_ack") {
      attachments?.handleFileAck(msg);
      return;
    }
    if (msg.type === "ready") {
      const wasReconnect = dot.dataset.hadConnected === "1";
      dot.classList.add("online");
      dot.dataset.hadConnected = "1";
      const hadQueued = outbox.size > 0;
      flushOutbox();
      if (wasReconnect || hadQueued) {
        showToast(hadQueued ? "Synced — sending queued messages" : "Back online — synced", { type: "success", duration: 2400 });
      }
      attachments?.onWsReady();
      groupsOrg?.refreshRelationships().then(() => {
        if (activeRail === "people") renderPeopleView();
      });
      groupsOrg?.refreshMessageRequests().then(() => {
        if (activeRail === "people") renderPeopleView();
      });
      refreshConversations();
      return;
    }
    if (msg.type === "msg_ack" || msg.type === "message:ack") {
      const ackId = msg.server_msg_id ?? msg.id;
      const ackTs = msg.created_at ?? msg.ts;
      outbox.delete(msg.client_msg_id);
      if (currentUser) localdb.deleteOutbox(currentUser.id, msg.client_msg_id);
      for (const [cid, list] of convMessages.entries()) {
        const target = list.find((m) => m.client_msg_id === msg.client_msg_id);
        if (target) {
          target.id = ackId;
          target.ts = ackTs;
          target.tick = msg.status || "sent";
          if (msg.attachment) target.attachment = msg.attachment;
          if (target._upload) delete target._upload;
          if (currentUser) localdb.putMessage(currentUser.id, target);
          if (target.e2ee && e2ee) {
            e2ee.cacheOwnMessageId(msg.client_msg_id, ackId, cid, target.text, target.reply_preview);
          }
          const c = conversations.find((x) => x.id === cid);
          if (c) {
            c.last_message = {
              id: ackId,
              sender_id: target.sender_id,
              sender_username: target.sender_username,
              sender_display_name: target.sender_display_name,
              text: target.e2ee ? "🔒" : (target.text || ""),
              kind: target.kind || "text",
              e2ee: Boolean(target.e2ee),
              ts: ackTs,
              tick: target.tick,
            };
            renderChatList();
          }
          if (activeConvId === cid) renderMessages(cid);
          break;
        }
      }
      scheduleRefreshConversations(300);
      return;
    }
    if (msg.type === "msg_new" || msg.type === "message:new") {
      const cid = msg.conversation_id;
      const conv = conversations.find((x) => x.id === cid);
      const peerId = conv && conv.type === "dm" && conv.other_user ? conv.other_user.id : null;
      const finalMsg = msg.e2ee && peerId && e2ee ? await e2ee.decryptDmMessage(cid, peerId, msg) : msg;
      const list = convMessages.get(cid) || [];
      const existing = list.find((m) => (finalMsg.id && m.id === finalMsg.id) || (finalMsg.client_msg_id && m.client_msg_id === finalMsg.client_msg_id));
      if (existing) {
        Object.assign(existing, finalMsg);
        delete existing._upload;
      } else {
        list.push(finalMsg);
        convMessages.set(cid, list);
      }
      if (currentUser) localdb.putMessage(currentUser.id, finalMsg);
      if (finalMsg.sender_id) setPeerTyping(cid, finalMsg.sender_id, finalMsg.sender_display_name, false);

      if (currentUser && finalMsg.sender_id !== currentUser.id && finalMsg.id) {
        if (ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: "message:delivered", conversation_id: cid, message_id: finalMsg.id }));
        }
      }
      if (activeConvId === cid) {
        renderMessages(cid);
        if (currentUser && finalMsg.sender_id !== currentUser.id && finalMsg.id && !(conv && conv.is_request)) {
          markConversationRead(cid, finalMsg.id);
        }
      } else if (currentUser && finalMsg.sender_id !== currentUser.id) {
        const isMuted = Boolean(conv && conv.muted_until !== null && conv.muted_until !== undefined && (conv.muted_until === 0 || conv.muted_until > Date.now() / 1000));
        const isMentioned = Boolean(
          Array.isArray(finalMsg.mentions) &&
          finalMsg.mentions.some((mm) => Number(mm.user_id) === Number(currentUser.id))
        );
        if (!isMuted || isMentioned) {
          playNotifySound();
          maybeDesktopNotify(
            finalMsg.e2ee ? "NetChat" : (finalMsg.sender_display_label || finalMsg.sender_display_name || finalMsg.sender_username),
            isMentioned && !finalMsg.e2ee ? `Mentioned you: ${finalMsg.text}` : (finalMsg.e2ee ? "New message" : finalMsg.text)
          );
        }
      }
      scheduleRefreshConversations(250);
      groupsOrg?.refreshMessageRequests().then(() => {
        if (activeRail === "people") renderPeopleView();
      });
      return;
    }
    if (msg.type === "receipt" || msg.type === "message:delivered" || msg.type === "message:read") {
      const status = msg.type === "message:delivered" ? "delivered" : (msg.type === "message:read" ? "read" : msg.status);
      const list = convMessages.get(msg.conversation_id) || [];
      const idSet = new Set(msg.message_ids || (msg.message_id ? [msg.message_id] : []));
      let changed = false;
      for (const m of list) {
        if (idSet.has(m.id)) {
          if (status === "read" || m.tick !== "read") {
            m.tick = status;
            changed = true;
          }
        }
      }
      if (status === "read" && msg.user_id) {
        const c = conversations.find((x) => x.id === msg.conversation_id);
        const lastReadMid = Number(msg.last_read_message_id || (msg.message_ids && Math.max(...msg.message_ids)) || 0);
        if (msg.self_sync && c && lastReadMid > 0) {
          c.unread_count = 0;
          c.is_unread_marked = false;
          c.last_read_message_id = Math.max(Number(c.last_read_message_id || 0), lastReadMid);
          renderChatList();
          updateTabUnreadTitle();
          return;
        }
        if (c && lastReadMid > 0) {
          c.member_reads = c.member_reads || [];
          const mr = c.member_reads.find((x) => Number(x.user_id) === Number(msg.user_id));
          if (mr) {
            mr.last_read_message_id = Math.max(mr.last_read_message_id, lastReadMid);
          } else {
            const ou = c.other_user && Number(c.other_user.id) === Number(msg.user_id) ? c.other_user : null;
            c.member_reads.push({
              user_id: msg.user_id,
              last_read_message_id: lastReadMid,
              username: ou?.username || "user",
              display_name: ou?.display_name || "User",
              avatar_color: ou?.avatar_color || 0,
              avatar_data: ou?.avatar_data || null,
            });
          }
          changed = true;
        }
      }
      if (changed && activeConvId === msg.conversation_id) renderMessages(msg.conversation_id);
      refreshConversations();
      return;
    }
    if (msg.type === "presence" || msg.type === "presence:update") {
      const isOnline = msg.is_online !== undefined ? Boolean(msg.is_online) : Boolean(msg.online);
      const lastSeen = msg.last_seen_at !== undefined ? msg.last_seen_at : msg.last_seen;
      for (const c of conversations) {
        if (c.type === "dm" && c.other_user && c.other_user.id === msg.user_id) {
          c.other_user.online = isOnline;
          c.other_user.last_seen_at = lastSeen;
        }
      }
      renderStoriesNotesTray();
      renderChatList();
      if (activeConvId !== null) updateConvHeader();
      return;
    }
    if (msg.type === "typing" || msg.type === "typing:start" || msg.type === "typing:stop") {
      const isOn = msg.type === "typing:start" ? true : (msg.type === "typing:stop" ? false : Boolean(msg.on));
      setPeerTyping(msg.conversation_id, msg.user_id || 0, msg.display_name || "Someone", isOn);
      return;
    }
    if (msg.type === "msg_edited" || msg.type === "message:edited") {
      const mid = msg.message_id ?? msg.id;
      const list = convMessages.get(msg.conversation_id) || [];
      const target = list.find((m) => m.id === mid);
      if (target) {
        if (msg.e2ee && msg.envelope && e2ee) {
          const conv = conversations.find((x) => x.id === msg.conversation_id);
          const peerId = conv && conv.type === "dm" && conv.other_user ? conv.other_user.id : null;
          if (peerId && currentUser && target.sender_id !== currentUser.id) {
            const dec = await e2ee.decryptDmMessage(msg.conversation_id, peerId, {
              ...target,
              envelope: msg.envelope,
              edited_at: msg.edited_at,
            });
            target.text = dec.text;
          }
          target.envelope = msg.envelope;
        } else {
          target.text = msg.content ?? msg.text;
        }
        target.edited_at = msg.edited_at;
        if (currentUser) localdb.putMessage(currentUser.id, target);
        if (activeConvId === msg.conversation_id) renderMessages(msg.conversation_id);
      }
      refreshConversations();
      return;
    }
    if (msg.type === "msg_deleted" || msg.type === "message:deleted" || msg.type === "message:unsent") {
      const mid = msg.message_id ?? msg.id;
      const list = convMessages.get(msg.conversation_id) || [];
      const scope = msg.type === "message:unsent" ? "all" : (msg.scope || "me");
      if (scope === "me") {
        const removed = list.find((m) => m.id === mid);
        convMessages.set(msg.conversation_id, list.filter((m) => m.id !== mid));
        if (currentUser && removed) localdb.deleteMessage(currentUser.id, removed);
      } else {
        const target = list.find((m) => m.id === mid);
        if (target) {
          target.deleted = true;
          target.text = "This message was deleted";
          target.envelope = null;
          target.attachment = null;
          target.deleted_for_all_at = msg.deleted_for_all_at || Math.floor(Date.now() / 1000);
          target.reactions = { counts: {}, mine: null, details: [] };
          if (currentUser) localdb.putMessage(currentUser.id, target);
        }
      }
      if (activeConvId === msg.conversation_id) {
        renderMessages(msg.conversation_id);
        renderPinnedBar();
      }
      refreshConversations();
      return;
    }
    if (msg.type === "reaction_update" || msg.type === "reaction:update") {
      const mid = msg.message_id ?? msg.id;
      const list = convMessages.get(msg.conversation_id) || [];
      const target = list.find((m) => m.id === mid);
      if (target) {
        target.reactions = { counts: msg.counts || {}, mine: msg.mine || null, details: msg.details || [] };
        if (currentUser) localdb.putMessage(currentUser.id, target);
        if (activeConvId === msg.conversation_id) renderMessages(msg.conversation_id);
      }
      return;
    }
    if (msg.type === "message:pinned") {
      const conv = conversations.find((x) => x.id === msg.conversation_id);
      if (conv && Array.isArray(msg.pinned_messages)) {
        conv.pinned_messages = msg.pinned_messages;
        if (currentUser) localdb.saveConversations(currentUser.id, conversations);
      }
      const list = convMessages.get(msg.conversation_id) || [];
      const target = list.find((m) => m.id === msg.message_id);
      if (target) target.pinned_at = msg.pinned ? (msg.pinned_at || Math.floor(Date.now() / 1000)) : null;
      if (activeConvId === msg.conversation_id) renderPinnedBar();
      return;
    }
    if (msg.type === "poll:updated" && msg.poll) {
      updatePollInState(msg.poll);
      return;
    }
    if (typeof msg.type === "string" && msg.type.startsWith("call:")) {
      const cal = calling || (await ensureCalling());
      if (cal) await cal.handleWsEvent(msg);
      return;
    }
    if (msg.type === "device:revoked") {
      doLogout("This device was revoked.");
      return;
    }
    if (msg.type === "conversation:preferences_updated" && msg.conversation_id) {
      const target = conversations.find((x) => x.id === msg.conversation_id);
      if (target) {
        if (msg.is_pinned !== undefined) target.is_pinned = Boolean(msg.is_pinned);
        if (msg.pinned !== undefined) target.pinned = Boolean(msg.pinned);
        if (msg.is_archived !== undefined) target.is_archived = Boolean(msg.is_archived);
        if (msg.archived !== undefined) target.archived = Boolean(msg.archived);
        if (msg.muted_until !== undefined) target.muted_until = msg.muted_until;
        if (msg.is_unread_marked !== undefined) target.is_unread_marked = Boolean(msg.is_unread_marked);
        renderChatList();
        if (activeConvId === target.id && infoDrawerOpen) renderInfoDrawer();
      } else {
        scheduleRefreshConversations(200);
      }
      return;
    }
    if (msg.type === "note:updated" || msg.type === "story:new") {
      if (ephemeral) ephemeral.refreshSocial();
      else ensureEphemeral().then((ep) => ep?.refreshSocial());
      return;
    }
    if (msg.type === "conversation:ephemeral_updated") {
      const target = conversations.find((x) => x.id === msg.conversation_id);
      if (target) {
        target.vanish_mode = Boolean(msg.vanish_mode);
        target.disappearing_sec = msg.disappearing_sec ?? null;
        if (activeConvId === target.id) {
          ensureEphemeral().then((ep) => ep?.applyVanishUi(target));
          if (infoDrawerOpen) renderInfoDrawer();
        }
      }
      return;
    }
    if (msg.type === "vanish:cleared" && Array.isArray(msg.message_ids)) {
      const gone = new Set(msg.message_ids.map(Number));
      const list = convMessages.get(msg.conversation_id) || [];
      convMessages.set(msg.conversation_id, list.filter((m) => !gone.has(Number(m.id))));
      if (activeConvId === msg.conversation_id) renderMessages(msg.conversation_id, true);
      scheduleRefreshConversations(150);
      return;
    }
    if (msg.type === "contact_updated" || msg.type === "block_updated" || msg.type === "relationship:updated") {
      refreshContacts();
      groupsOrg?.refreshRelationships().then(() => {
        if (activeRail === "people") renderPeopleView();
      });
      groupsOrg?.refreshMessageRequests();
      refreshConversations();
      if (infoDrawerOpen) renderInfoDrawer();
      return;
    }
    if (
      msg.type === "conversation_updated" ||
      msg.type === "conversation:updated" ||
      msg.type === "conversation:member_updated" ||
      msg.type === "member_added"
    ) {
      groupsOrg?.invalidateMemberCache(msg.conversation_id || null);
      if ((msg.type === "conversation_updated" || msg.type === "conversation:updated") && msg.conversation_id) {
        const target = conversations.find((x) => x.id === msg.conversation_id);
        if (target) {
          if (msg.theme_id) target.theme_id = msg.theme_id;
          if (msg.quick_emoji) target.quick_emoji = msg.quick_emoji;
          if (activeConvId === target.id) {
            applyChatTheme(target);
            if (infoDrawerOpen) renderInfoDrawer();
          }
        }
      }
      scheduleRefreshConversations(250);
      groupsOrg?.refreshMessageRequests().then(() => {
        if (activeRail === "people") renderPeopleView();
      });
      return;
    }
    if (msg.type === "member_removed") {
      if (currentUser && msg.user_id === currentUser.id) {
        if (activeConvId === msg.conversation_id) {
          activeConvId = null;
          showDetailPane("empty");
          toast("You are no longer a member of that group.", "info");
        }
        convMessages.delete(msg.conversation_id);
      }
      refreshConversations();
      return;
    }
    if (msg.type === "error") {
      toast(msg.text || "Error", "error");
    }
  };
}

function autoResizeTextarea(ta) {
  ta.style.height = "auto";
  ta.style.height = `${Math.min(140, Math.max(44, ta.scrollHeight))}px`;
}

// --- Profile & Settings ---
async function openSettingsView(focusTab = "settings") {
  activeConvId = null;
  renderChatList();
  showDetailPane("settings");
  document.getElementById("settings-title").textContent = focusTab === "profile" ? "Profile" : "Profile & Settings";
  history.replaceState(null, "", focusTab === "profile" ? "#profile" : "#settings");

  if (currentUser) {
    selectedAvatarColor = Number(currentUser.avatar_color || 0);
    pendingAvatarData = undefined;
    applyAvatarEl(document.getElementById("prof-avatar-preview"), currentUser);
    document.getElementById("prof-username").value = currentUser.username;
    document.getElementById("prof-invite").value = currentUser.invite_code || "";
    document.getElementById("prof-display").value = currentUser.display_name || "";
    document.getElementById("prof-full").value = currentUser.full_name || "";
    document.getElementById("prof-about").value = currentUser.about || "";
    renderColorSwatches();
  }
  document.getElementById("set-sound-toggle").checked = soundEnabled;
  document.getElementById("set-notif-toggle").checked = notifEnabled;

  try {
    const [privResp, sessResp, bakResp] = await Promise.all([
      apiFetch("/api/me/settings"),
      apiFetch("/api/auth/sessions"),
      apiFetch("/api/keys/me/backup"),
    ]);
    if (privResp.ok) {
      const p = await privResp.json();
      document.getElementById("priv-last-seen").value = p.last_seen_visibility;
      document.getElementById("priv-who-msg").value = p.who_can_message;
      const showActiveEl = document.getElementById("priv-show-active");
      if (showActiveEl) showActiveEl.checked = p.show_active !== false;
      document.getElementById("priv-read-receipts").checked = Boolean(p.read_receipts);
      document.getElementById("priv-discoverable").checked = Boolean(p.discoverable);
    }
    if (sessResp.ok) renderSessions(await sessResp.json());
    const idRec = e2ee?.getIdentity();
    const kidEl = document.getElementById("enc-key-id");
    const kcrEl = document.getElementById("enc-key-created");
    const kbkEl = document.getElementById("enc-backup-status");
    if (kidEl) kidEl.textContent = idRec ? idRec.keyId : "Not initialized";
    if (kcrEl) kcrEl.textContent = idRec ? new Date(idRec.createdAt * 1000).toLocaleString() : "—";
    if (kbkEl) {
      if (bakResp.ok) {
        const b = await bakResp.json();
        kbkEl.textContent = b.has_backup ? "Encrypted backup stored" : "No server backup";
      } else {
        kbkEl.textContent = "No server backup";
      }
    }
  } catch {}
  ensurePrivacySync().then((ps) => {
    ps?.refreshBackupStatus();
    ps?.refreshAppLockStatus(false);
    ps?.refresh2faStatus?.();
    ps?.refreshDevicesPanel();
  });
}

function renderColorSwatches() {
  const wrap = document.getElementById("prof-color-picker");
  wrap.replaceChildren();
  AVATAR_GRADIENTS.forEach((grad, idx) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `color-swatch ${selectedAvatarColor === idx ? "selected" : ""}`;
    btn.style.backgroundImage = grad;
    btn.setAttribute("aria-label", `Avatar gradient ${idx + 1}`);
    btn.onclick = () => {
      selectedAvatarColor = idx;
      pendingAvatarData = null;
      renderColorSwatches();
      applyAvatarEl(document.getElementById("prof-avatar-preview"), {
        ...currentUser,
        avatar_color: idx,
        avatar_data: null,
      });
    };
    wrap.appendChild(btn);
  });
}

function renderSessions(items) {
  const list = document.getElementById("sessions-list");
  list.replaceChildren();
  for (const s of items) {
    const row = document.createElement("div");
    row.className = "session-row";
    const left = document.createElement("div");
    const title = document.createElement("strong");
    title.textContent = `${s.device_label}${s.current ? " (This device)" : ""}`;
    const sub = document.createElement("div");
    sub.className = "muted";
    sub.style.fontSize = "11px";
    sub.textContent = `${s.ip || "-"} · Last active ${new Date(s.last_used_at * 1000).toLocaleString()}`;
    left.append(title, sub);
    row.appendChild(left);

    if (!s.current) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-danger";
      btn.textContent = "Log out";
      btn.onclick = async () => {
        const r = await apiFetch(`/api/auth/sessions/${s.id}`, { method: "DELETE" });
        if (r.ok) { toast("Session logged out", "info"); openSettingsView("settings"); }
      };
      row.appendChild(btn);
    }
    list.appendChild(row);
  }
}

async function resizeAvatarFile(file) {
  const img = new Image();
  const url = URL.createObjectURL(file);
  try {
    await new Promise((resolve, reject) => { img.onload = resolve; img.onerror = reject; img.src = url; });
    const canvas = document.createElement("canvas");
    canvas.width = 256;
    canvas.height = 256;
    const ctx = canvas.getContext("2d");
    const scale = Math.max(256 / img.width, 256 / img.height);
    const w = img.width * scale;
    const h = img.height * scale;
    ctx.drawImage(img, (256 - w) / 2, (256 - h) / 2, w, h);
    for (let q = 0.85; q >= 0.35; q -= 0.1) {
      const dataUrl = canvas.toDataURL("image/jpeg", q);
      if (dataUrl.length < 98 * 1024) return dataUrl;
    }
    return canvas.toDataURL("image/jpeg", 0.3);
  } finally {
    URL.revokeObjectURL(url);
  }
}

function doLogout(msg = "") {
  privacySync?.onLogout();
  calling?.endActiveCall();
  if (sessionToken) {
    fetch(apiUrl("/api/auth/logout"), {
      method: "POST",
      headers: { Authorization: `Bearer ${sessionToken}` },
    }).catch(() => {});
  }
  storeToken("", true);
  currentUser = null;
  activeConvId = null;
  conversations = [];
  conversationsNextCursor = null;
  convMessages.clear();
  convHasMore.clear();
  outbox.clear();
  for (const m of typingState.values()) {
    for (const v of m.values()) clearTimeout(v.timer);
  }
  typingState.clear();
  clearTimeout(typingStopTimer);
  if (reconnectTimer) clearTimeout(reconnectTimer);
  if (ws) { try { ws.close(); } catch {} ws = null; }
  document.getElementById("app-shell").hidden = true;
  document.getElementById("auth-view").hidden = false;
  switchAuthTab("login");
  if (msg) toast(msg, "info");
}

async function enterAppShell(loginPassword = null) {
  document.getElementById("auth-view").hidden = true;
  document.getElementById("app-shell").hidden = false;
  applyAvatarEl(document.getElementById("rail-avatar"), currentUser);
  applyAvatarEl(document.getElementById("list-avatar"), currentUser);
  const isAdminOrMod = currentUser && (currentUser.role === "admin" || currentUser.role === "moderator");
  const railAdmin = document.getElementById("rail-admin-link");
  const menuAdmin = document.getElementById("menu-admin-link");
  const newMenuAdmin = document.getElementById("new-menu-admin-link");
  if (railAdmin) railAdmin.hidden = !isAdminOrMod;
  if (menuAdmin) menuAdmin.hidden = !isAdminOrMod;
  if (newMenuAdmin) newMenuAdmin.hidden = !isAdminOrMod;
  showDetailPane("empty");
  syncComposerActionButtons();

  await localdb.init();
  if (currentUser) {
    try {
      const [cachedConvs, cachedOutbox] = await Promise.all([
        localdb.getConversations(currentUser.id),
        localdb.getOutbox(currentUser.id),
      ]);
      if (cachedConvs.length > 0 && conversations.length === 0) {
        conversations = cachedConvs;
        renderStoriesNotesTray();
        renderChatList();
      }
      for (const ob of cachedOutbox) {
        outbox.set(ob.client_msg_id, ob);
      }
    } catch {}
  }
  if (!onlineListenerAttached) {
    onlineListenerAttached = true;
    window.addEventListener("online", () => flushOutbox());
  }

  e2ee?.initForUser(currentUser, loginPassword).then(() => {
    renderChatList();
    if (activeConvId !== null) {
      updateConvHeader();
      renderMessages(activeConvId);
    }
  });
  refreshConversations();
  refreshContacts();
  fetch(apiUrl("/api/flags")).then((r) => (r.ok ? r.json() : null)).then((d) => {
    const fl = d && d.flags;
    if (!fl) return;
    window.NETCHAT_FLAGS = fl;
    const hideIfOff = (sel, enabled) => {
      document.querySelectorAll(sel).forEach((el) => { el.hidden = !enabled; });
    };
    hideIfOff('.rail-btn[data-rail="calls"], #conv-audio-call-btn, #conv-video-call-btn', fl.calls !== false);
    hideIfOff('.rail-btn[data-rail="stories"], #stories-notes-tray', fl.stories !== false);
    if (fl.e2ee_backup === false) {
      const card = document.getElementById("sec-backup-create-form")?.closest(".settings-card");
      if (card) card.hidden = true;
    }
  }).catch(() => {});
  groupsOrg?.refreshRelationships().then(() => {
    if (activeRail === "people") renderPeopleView();
  });
  groupsOrg?.refreshMessageRequests().then(() => {
    if (activeRail === "people") renderPeopleView();
  });
  connectChatWs();
  scheduleIdle(() => {
    ensureEphemeral().then((ep) => ep?.refreshSocial());
    ensurePrivacySync().then((ps) => {
      ps?.refreshAppLockStatus(true);
      ps?.registerCurrentDevice();
    });
  });
  if (pendingInviteCode) {
    const code = pendingInviteCode;
    pendingInviteCode = "";
    sessionStorage.removeItem("netchat_pending_invite");
    resolveAndPreviewInvite(code);
  } else if (pendingGroupCode) {
    const gcode = pendingGroupCode;
    pendingGroupCode = "";
    sessionStorage.removeItem("netchat_pending_group");
    resolveAndPreviewGroupInvite(gcode);
  } else if (window.location.hash === "#profile") {
    openSettingsView("profile");
  } else if (window.location.hash === "#settings") {
    openSettingsView("settings");
  }
}

async function refreshContacts() {
  try {
    const r = await apiFetch("/api/contacts");
    if (r.ok) {
      contactsList = await r.json();
      if (activeRail === "people") renderPeopleView();
      else if (activeRail === "calls") renderCallsView();
    }
  } catch {}
}

function renderContactsList() {
  const container = document.getElementById("chat-list-items");
  container.replaceChildren();
  const q = listQuery.trim().toLowerCase();
  const filtered = contactsList.filter((ct) => {
    if (!q) return true;
    return `${ct.display_label} ${ct.username}`.toLowerCase().includes(q);
  });
  if (filtered.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty-detail";
    empty.textContent = q ? "No contacts match your search." : "No contacts yet. Click + to add someone.";
    container.appendChild(empty);
    return;
  }
  let lastLetter = "";
  for (const ct of filtered) {
    const letter = (ct.display_label || "?").charAt(0).toUpperCase();
    if (letter !== lastLetter) {
      lastLetter = letter;
      const hdr = document.createElement("div");
      hdr.className = "contact-letter-header";
      hdr.textContent = letter;
      container.appendChild(hdr);
    }
    const row = document.createElement("div");
    row.className = "chat-list-row";
    const av = document.createElement("span");
    av.className = "avatar-circle";
    applyAvatarEl(av, ct);
    const info = document.createElement("div");
    info.style.cssText = "flex:1;min-width:0;cursor:pointer;";
    const nm = document.createElement("strong");
    nm.textContent = ct.display_label;
    const sub = document.createElement("div");
    sub.className = "muted";
    sub.style.fontSize = "12px";
    sub.textContent = `@${ct.username}`;
    info.append(nm, sub);
    info.onclick = async () => {
      const r = await apiFetch("/api/conversations/dm", {
        method: "POST",
        body: JSON.stringify({ user_id: ct.user_id }),
      });
      if (r.ok) {
        const dm = await r.json();
        await refreshConversations();
        openConversation(dm.id);
      } else {
        const err = await r.json().catch(() => ({}));
        toast(err.detail || "Cannot start chat", "error");
      }
    };

    const rmBtn = document.createElement("button");
    rmBtn.type = "button";
    rmBtn.className = "btn btn-ghost";
    rmBtn.textContent = "Remove";
    rmBtn.onclick = async () => {
      await apiFetch(`/api/contacts/${ct.user_id}`, { method: "DELETE" });
      toast("Contact removed", "info");
      refreshContacts();
    };
    row.append(av, info, rmBtn);
    container.appendChild(row);
  }
}

function drawQrToCanvas(text) {
  const canvas = document.getElementById("my-qr-canvas");
  if (!canvas || typeof window.qrcode !== "function") return;
  const qr = window.qrcode(0, "M");
  qr.addData(text);
  qr.make();
  const count = qr.getModuleCount();
  const ctx = canvas.getContext("2d");
  const size = canvas.width;
  const pad = 12;
  const cell = (size - pad * 2) / count;
  ctx.fillStyle = "#ffffff";
  ctx.fillRect(0, 0, size, size);
  ctx.fillStyle = "#0f172a";
  for (let r = 0; r < count; r++) {
    for (let c = 0; c < count; c++) {
      if (qr.isDark(r, c)) {
        ctx.fillRect(pad + c * cell, pad + r * cell, Math.ceil(cell), Math.ceil(cell));
      }
    }
  }
}

async function openMyInviteModal() {
  if (!currentUser) return;
  const link = `${window.location.origin}/#/invite/${currentUser.invite_code}`;
  document.getElementById("my-invite-link").value = link;
  document.getElementById("my-qr-share").hidden = !navigator.share;
  document.getElementById("my-invite-modal").hidden = false;
  await loadVendorScript("/static/vendor/qrcode.min.js", () => typeof window.qrcode === "function");
  drawQrToCanvas(link);
}

function stopScanCamera() {
  if (scanRaf) { cancelAnimationFrame(scanRaf); scanRaf = null; }
  if (scanStream) {
    scanStream.getTracks().forEach((t) => t.stop());
    scanStream = null;
  }
}

async function startScanCamera() {
  const statusEl = document.getElementById("scan-cam-status");
  const video = document.getElementById("scan-video");
  const canvas = document.getElementById("scan-canvas");
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    statusEl.textContent = "Camera unavailable (requires HTTPS or localhost). Use 'Paste link or code' instead.";
    return;
  }
  try {
    scanStream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" } });
    video.srcObject = scanStream;
    statusEl.textContent = "Point camera at a NetChat QR code...";
    const detector = "BarcodeDetector" in window ? new window.BarcodeDetector({ formats: ["qr_code"] }) : null;
    if (!detector) {
      await loadVendorScript("/static/vendor/jsQR.min.js", () => typeof window.jsQR === "function");
    }
    const tick = async () => {
      if (!scanStream) return;
      if (video.readyState === video.HAVE_ENOUGH_DATA) {
        if (detector) {
          try {
            const codes = await detector.detect(video);
            if (codes.length && codes[0].rawValue) {
              stopScanCamera();
              document.getElementById("scan-invite-modal").hidden = true;
              resolveAndPreviewInvite(codes[0].rawValue);
              return;
            }
          } catch {}
        } else if (typeof window.jsQR === "function") {
          canvas.width = video.videoWidth;
          canvas.height = video.videoHeight;
          const ctx = canvas.getContext("2d");
          ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
          const imgData = ctx.getImageData(0, 0, canvas.width, canvas.height);
          const code = window.jsQR(imgData.data, imgData.width, imgData.height);
          if (code && code.data) {
            stopScanCamera();
            document.getElementById("scan-invite-modal").hidden = true;
            resolveAndPreviewInvite(code.data);
            return;
          }
        }
      }
      scanRaf = requestAnimationFrame(tick);
    };
    scanRaf = requestAnimationFrame(tick);
  } catch {
    statusEl.textContent = "Camera permission denied or unavailable. Use 'Paste link or code'.";
  }
}

function openScanModal() {
  document.getElementById("scan-invite-modal").hidden = false;
  document.getElementById("scan-tab-cam").classList.add("active");
  document.getElementById("scan-tab-paste").classList.remove("active");
  document.getElementById("scan-cam-panel").hidden = false;
  document.getElementById("scan-paste-panel").hidden = true;
  startScanCamera();
}

async function resolveAndPreviewInvite(rawInput) {
  if (verifyScanCallback) {
    const cb = verifyScanCallback;
    verifyScanCallback = null;
    await cb(rawInput);
    return;
  }
  let code = String(rawInput || "").trim();
  const match = code.match(/\/invite\/([A-Za-z0-9_-]+)/);
  if (match) code = match[1];
  if (!code) return;
  const resp = await apiFetch(`/api/invites/${encodeURIComponent(code)}`);
  if (!resp.ok) {
    toast("Invite link is invalid or unavailable.", "error");
    return;
  }
  const card = await resp.json();
  showInvitePreview(card);
}

function showInvitePreview(card) {
  const modal = document.getElementById("invite-preview-modal");
  const body = document.getElementById("inv-prev-body");
  body.replaceChildren();
  const av = document.createElement("div");
  av.className = "avatar-circle lg";
  applyAvatarEl(av, card);
  const name = document.createElement("h3");
  name.style.margin = "4px 0 0";
  name.textContent = card.display_label || card.display_name;
  const uname = document.createElement("div");
  uname.className = "muted";
  uname.textContent = `@${card.username}`;
  const ab = document.createElement("p");
  ab.className = "muted";
  ab.style.fontSize = "13px";
  ab.textContent = card.about || "";

  const btns = document.createElement("div");
  btns.style.cssText = "display:flex;gap:8px;margin-top:8px;flex-wrap:wrap;justify-content:center;";
  const friendCtrl = groupsOrg
    ? groupsOrg.createFriendActionControls(card.id, { initialStatus: card.relationship_status || "none" })
    : (() => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "btn";
        b.textContent = card.is_contact ? "In Contacts" : "Add contact";
        b.disabled = Boolean(card.is_contact);
        b.onclick = async () => {
          const r = await apiFetch("/api/contacts", { method: "POST", body: JSON.stringify({ user_id: card.id }) });
          if (r.ok) {
            b.textContent = "In Contacts";
            b.disabled = true;
            toast("Contact added", "success");
            refreshContacts();
          }
        };
        return b;
      })();
  const msgBtn = document.createElement("button");
  msgBtn.type = "button";
  msgBtn.className = "btn btn-primary";
  msgBtn.textContent = "Message";
  msgBtn.onclick = async () => {
    const r = await apiFetch("/v1/conversations", { method: "POST", body: JSON.stringify({ type: "direct", user_id: card.id }) });
    if (r.ok) {
      const dm = await r.json();
      modal.hidden = true;
      await refreshConversations();
      openConversation(dm.id);
    } else {
      const err = await r.json().catch(() => ({}));
      toast(err.detail || "Cannot message this user", "error");
    }
  };
  btns.append(friendCtrl, msgBtn);
  body.append(av, name, uname, ab, btns);
  modal.hidden = false;
}

function openContactInfoModal(conv) {
  if (!conv || conv.type !== "dm" || !conv.other_user) return;
  const u = conv.other_user;
  const modal = document.getElementById("contact-info-modal");
  const body = document.getElementById("cinfo-body");
  body.replaceChildren();

  const av = document.createElement("div");
  av.className = "avatar-circle lg";
  av.style.margin = "0 auto";
  applyAvatarEl(av, u);

  const labelEl = document.createElement("h3");
  labelEl.style.cssText = "margin:4px 0 0;text-align:center;";
  labelEl.textContent = u.display_label;
  const subEl = document.createElement("div");
  subEl.className = "muted";
  subEl.style.cssText = "text-align:center;font-size:12px;";
  subEl.textContent = `@${u.username} · Name they set: ${u.display_name}`;
  const abEl = document.createElement("p");
  abEl.className = "muted";
  abEl.style.cssText = "text-align:center;font-size:13px;";
  abEl.textContent = u.about || "";

  // Friend status & Add / Accept / Remove Friend controls
  const friendControlsSlot = document.createElement("div");
  friendControlsSlot.style.cssText = "display:flex;justify-content:center;margin:2px 0 6px;";
  const mountFriendControls = () => {
    if (!groupsOrg) return;
    friendControlsSlot.replaceChildren(
      groupsOrg.createFriendActionControls(u.id, {
        initialStatus: u.is_friend ? "friend" : undefined,
        onUpdated: async () => {
          await refreshConversations();
          if (infoDrawerOpen) renderInfoDrawer();
          updateConvHeader();
        },
      })
    );
  };
  mountFriendControls();
  groupsOrg?.refreshRelationships().then(() => {
    if (!modal.hidden) mountFriendControls();
  });

  // Inline nickname edit
  const nickRow = document.createElement("div");
  nickRow.className = "pw-row";
  const nickInp = document.createElement("input");
  nickInp.type = "text";
  nickInp.maxLength = 30;
  nickInp.placeholder = "Private contact nickname...";
  nickInp.value = u.nickname || "";
  const saveNickBtn = document.createElement("button");
  saveNickBtn.type = "button";
  saveNickBtn.className = "btn btn-primary";
  saveNickBtn.textContent = "Save";
  saveNickBtn.onclick = async () => {
    await apiFetch("/api/contacts", { method: "POST", body: JSON.stringify({ user_id: u.id }) });
    const r = await apiFetch(`/api/contacts/${u.id}`, { method: "PATCH", body: JSON.stringify({ nickname: nickInp.value }) });
    if (r.ok) {
      toast("Nickname saved", "success");
      await refreshContacts();
      await refreshConversations();
      modal.hidden = true;
    }
  };
  nickRow.append(nickInp, saveNickBtn);

  const reportChkLbl = document.createElement("label");
  reportChkLbl.className = "checkbox-row";
  const reportChk = document.createElement("input");
  reportChk.type = "checkbox";
  const reportTxt = document.createElement("span");
  reportTxt.textContent = "Also report this user";
  reportChkLbl.append(reportChk, reportTxt);

  const blkBtn = document.createElement("button");
  blkBtn.type = "button";
  blkBtn.className = `btn ${u.is_blocked_by_me ? "btn-primary" : "btn-danger"}`;
  blkBtn.textContent = u.is_blocked_by_me ? "Unblock User" : "Block User";
  blkBtn.onclick = async () => {
    if (u.is_blocked_by_me) {
      await apiFetch(`/api/blocks/${u.id}`, { method: "DELETE" });
      toast("User unblocked", "info");
    } else {
      await apiFetch("/api/blocks", { method: "POST", body: JSON.stringify({ user_id: u.id, also_report: reportChk.checked }) });
      toast("User blocked", "info");
    }
    await refreshConversations();
    modal.hidden = true;
  };

  const delChatBtn = document.createElement("button");
  delChatBtn.type = "button";
  delChatBtn.className = "btn";
  delChatBtn.textContent = conv.archived ? "Unarchive Chat" : "Archive / Hide Chat";
  delChatBtn.onclick = async () => {
    const nextArch = !conv.archived;
    await apiFetch(`/api/conversations/${conv.id}/me`, { method: "PATCH", body: JSON.stringify({ archived: nextArch }) });
    modal.hidden = true;
    if (nextArch) {
      activeConvId = null;
      showDetailPane("empty");
    }
    toast(nextArch ? "Chat archived" : "Chat unarchived", "info");
    refreshConversations();
  };

  body.append(av, labelEl, subEl, abEl, friendControlsSlot, nickRow);
  if (!u.is_blocked_by_me) body.appendChild(reportChkLbl);
  body.append(blkBtn, delChatBtn);

  // Phase B: Encryption & Safety Number verification section
  if (e2ee && e2ee.getIdentity()) {
    const encSec = document.createElement("div");
    encSec.className = "e2ee-section";
    const eh = document.createElement("strong");
    eh.textContent = "🔒 Encryption";
    const ep = document.createElement("div");
    ep.className = "muted";
    ep.style.fontSize = "12px";
    ep.textContent = "Messages are end to end encrypted. Compare this safety number with your contact:";
    const snGrid = document.createElement("div");
    snGrid.className = "safety-num-grid";
    snGrid.textContent = "Loading...";
    const qrCanv = document.createElement("canvas");
    qrCanv.width = 160;
    qrCanv.height = 160;
    qrCanv.style.cssText = "margin:4px auto;border-radius:8px;display:block;";

    const verRow = document.createElement("div");
    verRow.style.cssText = "display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;";
    const verLbl = document.createElement("label");
    verLbl.className = "checkbox-row";
    const verChk = document.createElement("input");
    verChk.type = "checkbox";
    verLbl.append(verChk, document.createTextNode("Mark as verified"));
    const scanBtn = document.createElement("button");
    scanBtn.type = "button";
    scanBtn.className = "btn";
    scanBtn.textContent = "Scan to verify";
    verRow.append(verLbl, scanBtn);

    encSec.append(eh, ep, snGrid, qrCanv, verRow);
    body.appendChild(encSec);

    e2ee.getSafetyNumberForPeer(u.id).then((sn) => {
      snGrid.replaceChildren();
      if (!sn) {
        snGrid.textContent = "Peer has not uploaded an E2EE key yet.";
        qrCanv.hidden = true;
        verRow.hidden = true;
        return;
      }
      for (const grp of sn.safetyNumber.split(" ")) {
        const sp = document.createElement("span");
        sp.textContent = grp;
        snGrid.appendChild(sp);
      }
      verChk.checked = sn.verified;
      verChk.onchange = async () => {
        await e2ee.setPeerVerified(u.id, verChk.checked);
        toast(verChk.checked ? "Contact marked as verified" : "Verification cleared", "info");
        if (activeConvId === conv.id) updateConvHeader();
      };
      loadVendorScript("/static/vendor/qrcode.min.js", () => typeof window.qrcode === "function").then((ok) => {
        if (!ok || typeof window.qrcode !== "function") return;
        const qr = window.qrcode(0, "M");
        qr.addData(`netchat-safety:${sn.safetyNumber}`);
        qr.make();
        const cnt = qr.getModuleCount();
        const qctx = qrCanv.getContext("2d");
        const cell = (160 - 16) / cnt;
        qctx.fillStyle = "#fff";
        qctx.fillRect(0, 0, 160, 160);
        qctx.fillStyle = "#0f172a";
        for (let r = 0; r < cnt; r++) {
          for (let c = 0; c < cnt; c++) {
            if (qr.isDark(r, c)) qctx.fillRect(8 + c * cell, 8 + r * cell, Math.ceil(cell), Math.ceil(cell));
          }
        }
      });
      scanBtn.onclick = () => {
        verifyScanCallback = async (scanned) => {
          const clean = String(scanned || "").replace(/^netchat-safety:/, "").trim();
          if (clean === sn.safetyNumber) {
            await e2ee.setPeerVerified(u.id, true);
            verChk.checked = true;
            toast("Safety number matched! Contact verified.", "success");
            if (activeConvId === conv.id) updateConvHeader();
          } else {
            toast("Safety number did NOT match!", "error");
          }
        };
        openScanModal();
      };
    });
  }

  attachments?.renderMediaDrawerSection(body, conv.id);
  modal.hidden = false;
}

function switchNavTab(tabName) {
  activeRail = tabName;
  document.querySelectorAll(".rail-btn[data-rail]").forEach((b) => {
    b.classList.toggle("active", b.dataset.rail === tabName);
  });
  const settingsBtn = document.getElementById("rail-settings-btn");
  if (settingsBtn) settingsBtn.classList.remove("active");

  const titles = { chats: "Chats", calls: "Calls", people: "People", stories: "Stories" };
  document.getElementById("list-pane-title").textContent = titles[tabName] || "Chats";
  history.replaceState(null, "", `#${tabName}`);

  const isChats = tabName === "chats";
  const tray = document.getElementById("stories-notes-tray");
  const chips = document.getElementById("chat-filter-chips");
  const chatItems = document.getElementById("chat-list-items");
  const callsView = document.getElementById("calls-sub-view");
  const peopleView = document.getElementById("people-sub-view");
  const storiesView = document.getElementById("stories-sub-view");
  if (tray) tray.hidden = !isChats;
  if (chips) chips.hidden = !isChats;
  if (chatItems) chatItems.hidden = !isChats;
  if (callsView) callsView.hidden = tabName !== "calls";
  if (peopleView) peopleView.hidden = tabName !== "people";
  if (storiesView) storiesView.hidden = tabName !== "stories";

  if (window.innerWidth <= 768) {
    showDetailPane("empty");
  } else if (!document.getElementById("settings-view").hidden) {
    showDetailPane(activeConvId !== null ? "conv" : "empty");
  }

  if (tabName === "calls") {
    ensureCalling().then((cal) => {
      if (cal && activeRail === "calls") renderCallsView();
    });
    renderCallsView();
  } else if (tabName === "people") {
    renderPeopleView();
    Promise.all([
      groupsOrg?.refreshRelationships(),
      groupsOrg?.refreshMessageRequests(),
      refreshContacts(),
    ]).then(() => {
      if (activeRail === "people") renderPeopleView();
    });
  } else if (tabName === "stories") {
    ensureEphemeral().then((ep) => {
      if (ep && activeRail === "stories") renderStoriesView();
    });
    renderStoriesView();
  } else {
    renderStoriesNotesTray();
    renderChatList();
  }
}

function initShellHandlers() {
  document.querySelectorAll(".rail-btn[data-rail]").forEach((btn) => {
    btn.onclick = () => switchNavTab(btn.dataset.rail);
  });

  const railSettingsBtn = document.getElementById("rail-settings-btn");
  if (railSettingsBtn) {
    railSettingsBtn.onclick = () => {
      railSettingsBtn.classList.add("active");
      openSettingsView("settings");
    };
  }

  const devBtn = document.getElementById("rail-devtools-btn");
  const devMenu = document.getElementById("rail-devtools-menu");
  if (devBtn && devMenu) {
    devBtn.onclick = (e) => {
      e.stopPropagation();
      const open = devMenu.hidden;
      devMenu.hidden = !open;
      devBtn.setAttribute("aria-expanded", String(open));
    };
  }

  const listAvatarBtn = document.getElementById("list-avatar-btn");
  if (listAvatarBtn) {
    listAvatarBtn.onclick = () => openSettingsView("profile");
  }

  const avBtn = document.getElementById("rail-avatar-btn");
  const avMenu = document.getElementById("rail-avatar-menu");
  avBtn.onclick = () => {
    const open = avMenu.hidden;
    avMenu.hidden = !open;
    avBtn.setAttribute("aria-expanded", String(open));
  };
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".avatar-menu-wrap")) avMenu.hidden = true;
    if (devMenu && !e.target.closest("#rail-devtools-menu") && !e.target.closest("#rail-devtools-btn")) devMenu.hidden = true;
    if (!e.target.closest("#chat-ctx-menu")) document.getElementById("chat-ctx-menu").hidden = true;
    if (!e.target.closest(".conv-composer-wrap")) document.getElementById("conv-emoji-popup").hidden = true;
  });

  document.getElementById("menu-profile-btn").onclick = () => { avMenu.hidden = true; openSettingsView("profile"); };
  const menuSettingsBtn = document.getElementById("menu-settings-btn");
  if (menuSettingsBtn) menuSettingsBtn.onclick = () => { avMenu.hidden = true; openSettingsView("settings"); };
  document.getElementById("menu-logout-btn").onclick = () => { avMenu.hidden = true; doLogout("Logged out."); };
  const settingsLogoutBtn = document.getElementById("settings-logout-btn");
  if (settingsLogoutBtn) settingsLogoutBtn.onclick = () => doLogout("Logged out.");

  document.getElementById("chat-list-search").oninput = (e) => {
    listQuery = e.target.value;
    if (activeRail === "people") renderPeopleView();
    else if (activeRail === "calls") renderCallsView();
    else if (activeRail === "stories") renderStoriesView();
    else renderChatList();
  };
  document.getElementById("chat-filter-chips").addEventListener("click", (e) => {
    const chip = e.target.closest(".chip");
    if (!chip) return;
    document.querySelectorAll("#chat-filter-chips .chip").forEach((c) => c.classList.remove("active"));
    chip.classList.add("active");
    listFilter = chip.dataset.filter;
    renderChatList();
  });

  // Context menu actions (Step 4: pin, mute durations, archive, mark unread, delete thread)
  document.getElementById("chat-ctx-menu").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-ctx]");
    if (!btn || !ctxTargetConv) return;
    const conv = ctxTargetConv;
    document.getElementById("chat-ctx-menu").hidden = true;
    const act = btn.dataset.ctx;
    if (act === "pin") {
      await groupsOrg.patchConvPreferences(conv.id, { is_pinned: !conv.pinned });
    } else if (act === "archive") {
      const prevArchived = Boolean(conv.archived);
      const nextArchived = !prevArchived;
      conv.archived = nextArchived;
      conv.is_archived = nextArchived;
      renderChatList();
      showToast(nextArchived ? "Chat archived" : "Chat unarchived", {
        type: "info",
        duration: 5000,
        actionLabel: "Undo",
        onAction: () => {
          conv.archived = prevArchived;
          conv.is_archived = prevArchived;
          renderChatList();
          showToast(prevArchived ? "Archive restored" : "Unarchive undone", { type: "success" });
        },
        onExpire: async () => {
          await groupsOrg.patchConvPreferences(conv.id, { is_archived: nextArchived });
        },
      });
    } else if (act === "mute15m") {
      await groupsOrg.patchConvPreferences(conv.id, { muted_until: "15m" });
    } else if (act === "mute1h") {
      await groupsOrg.patchConvPreferences(conv.id, { muted_until: "1h" });
    } else if (act === "mute8h") {
      await groupsOrg.patchConvPreferences(conv.id, { muted_until: "8h" });
    } else if (act === "mute24h") {
      await groupsOrg.patchConvPreferences(conv.id, { muted_until: "24h" });
    } else if (act === "muteForever") {
      const val = conv.muted_until === 0 ? null : "always";
      await groupsOrg.patchConvPreferences(conv.id, { muted_until: val });
    } else if (act === "unread") {
      await groupsOrg.patchConvPreferences(conv.id, { is_unread_marked: true });
    } else if (act === "read") {
      if (conv.last_message) await markConversationRead(conv.id, conv.last_message.id);
      await groupsOrg.patchConvPreferences(conv.id, { is_unread_marked: false });
    } else if (act === "clearDraft") {
      const key = DRAFT_PREFIX + conv.id;
      let prevDraft = "";
      try { prevDraft = localStorage.getItem(key) || ""; } catch {}
      if (!prevDraft.trim()) {
        showToast("No saved draft for this chat", { type: "info", duration: 2200 });
        return;
      }
      try { localStorage.removeItem(key); } catch {}
      if (activeConvId === conv.id) {
        const inp = document.getElementById("conv-input");
        if (inp) { inp.value = ""; autoResizeTextarea(inp); syncComposerActionButtons(); }
      }
      showToast("Draft cleared", {
        type: "info",
        duration: 5000,
        actionLabel: "Undo",
        onAction: () => {
          try { localStorage.setItem(key, prevDraft); } catch {}
          if (activeConvId === conv.id) {
            const inp = document.getElementById("conv-input");
            if (inp) { inp.value = prevDraft; autoResizeTextarea(inp); syncComposerActionButtons(); }
          }
          showToast("Draft restored", { type: "success" });
        },
      });
      return;
    } else if (act === "deleteThread") {
      await groupsOrg.deleteThreadForMe(conv.id);
    }
    refreshConversations();
  });

  // New DM / Add Contact modal & + menu
  const dmModal = document.getElementById("new-dm-modal");
  const dmSearch = document.getElementById("new-dm-search");
  const dmResults = document.getElementById("new-dm-results");
  let dmSearchTimer = null;
  async function searchDmUsers() {
    const q = dmSearch.value.trim();
    if (q.length < 2) {
      dmResults.replaceChildren();
      const hint = document.createElement("div");
      hint.className = "muted";
      hint.style.fontSize = "12px";
      hint.textContent = "Type at least 2 characters to search.";
      dmResults.appendChild(hint);
      return;
    }
    const resp = await apiFetch(`/api/users/search?q=${encodeURIComponent(q)}`);
    if (!resp.ok) return;
    const users = await resp.json();
    dmResults.replaceChildren();
    if (users.length === 0) {
      const none = document.createElement("div");
      none.className = "muted";
      none.style.fontSize = "12px";
      none.textContent = "No matching users found.";
      dmResults.appendChild(none);
      return;
    }
    for (const u of users) {
      const row = document.createElement("div");
      row.className = "chat-list-row";
      const av = document.createElement("span");
      av.className = "avatar-circle";
      applyAvatarEl(av, u);
      const info = document.createElement("div");
      info.style.cssText = "flex:1;min-width:0;";
      const nm = document.createElement("strong");
      nm.textContent = u.display_name;
      const un = document.createElement("div");
      un.className = "muted";
      un.style.fontSize = "12px";
      un.textContent = `@${u.username}`;
      info.append(nm, un);

      const friendControl = groupsOrg
        ? groupsOrg.createFriendActionControls(u.id, { compact: true, initialStatus: u.relationship_status || "none" })
        : (() => {
            const addB = document.createElement("button");
            addB.type = "button";
            addB.className = "btn";
            addB.textContent = u.is_contact ? "Added" : "Add Friend";
            addB.disabled = Boolean(u.is_contact);
            addB.onclick = async () => {
              await apiFetch("/api/contacts", { method: "POST", body: JSON.stringify({ user_id: u.id }) });
              addB.textContent = "Added";
              addB.disabled = true;
              refreshContacts();
            };
            return addB;
          })();

      const msgB = document.createElement("button");
      msgB.type = "button";
      msgB.className = "btn btn-primary";
      msgB.textContent = "Message";
      msgB.onclick = async () => {
        const r = await apiFetch("/v1/conversations", {
          method: "POST",
          body: JSON.stringify({ type: "direct", user_id: u.id }),
        });
        if (r.ok) {
          const dm = await r.json();
          dmModal.hidden = true;
          await refreshConversations();
          openConversation(dm.id);
        } else {
          const err = await r.json().catch(() => ({}));
          toast(err.detail || "Cannot message this user", "error");
        }
      };
      row.append(av, info, friendControl, msgB);
      dmResults.appendChild(row);
    }
  }
  const newChatMenu = document.getElementById("new-chat-menu");
  document.getElementById("new-chat-btn").onclick = (e) => {
    e.stopPropagation();
    newChatMenu.hidden = !newChatMenu.hidden;
  };
  document.addEventListener("click", (e) => {
    if (!e.target.closest("#new-chat-menu") && !e.target.closest("#new-chat-btn")) {
      newChatMenu.hidden = true;
    }
  });
  newChatMenu.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-newact]");
    if (!btn) return;
    newChatMenu.hidden = true;
    const act = btn.dataset.newact;
    if (act === "chat" || act === "contact") {
      document.getElementById("new-dm-title").textContent = act === "contact" ? "Add Contact" : "New Chat";
      dmModal.hidden = false;
      searchDmUsers();
      dmSearch.focus();
    } else if (act === "myqr") {
      openMyInviteModal();
    } else if (act === "scan") {
      openScanModal();
    } else if (act === "group") {
      openCreateGroupWizard();
    } else if (act === "settings") {
      openSettingsView("settings");
    } else if (act === "logout") {
      doLogout("Logged out.");
    }
  });
  document.getElementById("new-dm-close").onclick = () => { dmModal.hidden = true; };
  dmSearch.oninput = () => { clearTimeout(dmSearchTimer); dmSearchTimer = setTimeout(searchDmUsers, 300); };

  // My Invite & QR handlers
  document.getElementById("my-qr-close").onclick = () => { document.getElementById("my-invite-modal").hidden = true; };
  document.getElementById("my-qr-copy").onclick = () => {
    navigator.clipboard?.writeText(document.getElementById("my-invite-link").value);
    showToast("Link copied to clipboard", { type: "success", duration: 2400 });
  };
  document.getElementById("my-qr-share").onclick = () => {
    navigator.share?.({ title: "Join me on NetChat", url: document.getElementById("my-invite-link").value });
  };
  document.getElementById("my-qr-download").onclick = () => {
    const a = document.createElement("a");
    a.href = document.getElementById("my-qr-canvas").toDataURL("image/png");
    a.download = `netchat-${currentUser?.username || "invite"}.png`;
    a.click();
  };
  document.getElementById("my-qr-regen").onclick = async () => {
    const r = await apiFetch("/api/me/invite/regenerate", { method: "POST" });
    if (r.ok) {
      const d = await r.json();
      currentUser.invite_code = d.invite_code;
      openMyInviteModal();
      toast("Invite link regenerated", "success");
    }
  };

  // Scan / Paste Invite handlers
  document.getElementById("scan-close").onclick = () => {
    stopScanCamera();
    document.getElementById("scan-invite-modal").hidden = true;
  };
  document.getElementById("scan-tab-cam").onclick = () => {
    document.getElementById("scan-tab-cam").classList.add("active");
    document.getElementById("scan-tab-paste").classList.remove("active");
    document.getElementById("scan-cam-panel").hidden = false;
    document.getElementById("scan-paste-panel").hidden = true;
    startScanCamera();
  };
  document.getElementById("scan-tab-paste").onclick = () => {
    stopScanCamera();
    document.getElementById("scan-tab-paste").classList.add("active");
    document.getElementById("scan-tab-cam").classList.remove("active");
    document.getElementById("scan-paste-panel").hidden = false;
    document.getElementById("scan-cam-panel").hidden = true;
  };
  document.getElementById("scan-paste-panel").onsubmit = (e) => {
    e.preventDefault();
    const val = document.getElementById("scan-paste-input").value.trim();
    if (val) {
      document.getElementById("scan-invite-modal").hidden = true;
      resolveAndPreviewInvite(val);
    }
  };

  document.getElementById("inv-prev-close").onclick = () => { document.getElementById("invite-preview-modal").hidden = true; };
  document.getElementById("cinfo-close").onclick = () => { document.getElementById("contact-info-modal").hidden = true; };
  document.addEventListener("click", (e) => {
    const bd = e.target;
    if (!(bd instanceof HTMLElement) || !bd.classList.contains("modal-backdrop")) return;
    if (bd.id === "e2ee-unlock-modal") return;
    if (bd.id === "scan-invite-modal") stopScanCamera();
    bd.hidden = true;
  });
  document.getElementById("conv-header-info-btn").onclick = () => {
    setInfoDrawerOpen(!infoDrawerOpen);
  };
  const infoToggleBtn = document.getElementById("conv-info-toggle-btn");
  if (infoToggleBtn) {
    infoToggleBtn.onclick = () => setInfoDrawerOpen(!infoDrawerOpen);
  }
  const infoCloseBtn = document.getElementById("conv-info-drawer-close");
  if (infoCloseBtn) {
    infoCloseBtn.onclick = () => setInfoDrawerOpen(false);
  }
  const audioCallBtn = document.getElementById("conv-audio-call-btn");
  if (audioCallBtn) {
    audioCallBtn.onclick = async () => {
      const c = conversations.find((x) => x.id === activeConvId);
      if (!c) { toast("Open a conversation first.", "info"); return; }
      const cal = await ensureCalling();
      cal?.startCall(c.id, "audio", convDisplayName(c));
    };
  }
  const videoCallBtn = document.getElementById("conv-video-call-btn");
  if (videoCallBtn) {
    videoCallBtn.onclick = async () => {
      const c = conversations.find((x) => x.id === activeConvId);
      if (!c) { toast("Open a conversation first.", "info"); return; }
      const cal = await ensureCalling();
      cal?.startCall(c.id, "video", convDisplayName(c));
    };
  }
  document.getElementById("cg-close").onclick = () => { document.getElementById("create-group-modal").hidden = true; };
  document.getElementById("ginfo-close").onclick = () => { document.getElementById("group-info-modal").hidden = true; };
  document.getElementById("gjoin-close").onclick = () => { document.getElementById("group-join-modal").hidden = true; };
  document.getElementById("conv-unblock-btn").onclick = async () => {
    const c = conversations.find((x) => x.id === activeConvId);
    if (c && c.other_user) {
      await apiFetch(`/api/blocks/${c.other_user.id}`, { method: "DELETE" });
      toast("User unblocked", "info");
      refreshConversations();
    }
  };

  document.getElementById("conv-back-btn").onclick = () => { activeConvId = null; showDetailPane("empty"); };
  document.getElementById("settings-back-btn").onclick = () => showDetailPane("empty");
  document.getElementById("settings-theme-btn").onclick = () => { toggleTheme(); syncThemeButtons(); };

  // Scroll & infinite load older
  const msgBox = document.getElementById("conv-messages");
  const scrollBtn = document.getElementById("scroll-latest-btn");
  msgBox.onscroll = () => {
    if (msgBox.scrollTop < 40 && activeConvId !== null) loadOlderMessages(activeConvId);
    const away = msgBox.scrollHeight - msgBox.scrollTop - msgBox.clientHeight > 120;
    scrollBtn.hidden = !away;
  };
  scrollBtn.onclick = () => { msgBox.scrollTop = msgBox.scrollHeight; };

  const camBtn = document.getElementById("conv-camera-btn");
  if (camBtn) {
    camBtn.onclick = () => document.getElementById("att-input-camera")?.click();
  }
  const galBtn = document.getElementById("conv-gallery-btn");
  if (galBtn) {
    galBtn.onclick = () => document.getElementById("att-input-media")?.click();
  }
  const attMenu = document.getElementById("conv-attach-menu");
  if (attMenu) {
    attMenu.addEventListener("click", (e) => {
      const fBtn = e.target.closest("[data-att-future]");
      if (!fBtn) return;
      attMenu.hidden = true;
      toast("Polls and Location sharing are scheduled in Step 3.", "info");
    });
  }
  const quickEmojiBtn = document.getElementById("conv-quick-emoji-btn");
  if (quickEmojiBtn) {
    quickEmojiBtn.onclick = () => {
      if (activeConvId === null) return;
      const c = conversations.find((x) => x.id === activeConvId);
      const em = (c && c.quick_emoji) || "👍";
      sendOptimisticMessage(activeConvId, em);
    };
  }

  // Composer: auto-grow, Enter to send, Shift+Enter newline, drafts, typing, emoji, @mentions
  const convInput = document.getElementById("conv-input");
  convInput.oninput = () => {
    autoResizeTextarea(convInput);
    syncComposerActionButtons();
    if (activeConvId !== null) {
      groupsOrg?.handleMentionInput(convInput, activeConvId);
      try { localStorage.setItem(DRAFT_PREFIX + activeConvId, convInput.value); } catch {}
      const now = Date.now();
      if (convInput.value.trim().length > 0) {
        if (ws && ws.readyState === WebSocket.OPEN && now - lastTypingSentAt > 2000) {
          lastTypingSentAt = now;
          ws.send(JSON.stringify({ type: "typing:start", conversation_id: activeConvId }));
        }
        clearTimeout(typingStopTimer);
        typingStopTimer = setTimeout(() => emitTypingStop(), 3500);
      } else {
        emitTypingStop();
      }
    }
  };
  convInput.onkeydown = (e) => {
    if (groupsOrg?.handleMentionKeydown(e, convInput)) return;
    if (e.key === "Escape") {
      cancelEditMode();
      clearReplyTarget();
      return;
    }
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      document.getElementById("conv-form").requestSubmit();
    }
  };
  document.getElementById("conv-form").onsubmit = async (e) => {
    e.preventDefault();
    if (activeConvId === null) return;
    const txt = convInput.value.trim();
    if (!txt) return;
    emitTypingStop();
    if (editingMsg) {
      const targetMsg = editingMsg;
      const eid = targetMsg.id;
      cancelEditMode();
      if (ws && ws.readyState === WebSocket.OPEN) {
        if (targetMsg.e2ee && e2ee) {
          const conv = conversations.find((x) => x.id === activeConvId);
          const peerId = conv && conv.type === "dm" && conv.other_user ? conv.other_user.id : null;
          if (peerId) {
            const newEnv = await e2ee.encryptDmMessage(activeConvId, peerId, targetMsg.client_msg_id, txt, targetMsg.reply_preview);
            if (newEnv) {
              targetMsg.text = txt;
              targetMsg.envelope = newEnv;
              await e2ee.cacheOwnMessageId(targetMsg.client_msg_id, eid, activeConvId, txt, targetMsg.reply_preview, Math.floor(Date.now() / 1000));
              ws.send(JSON.stringify({ type: "message:edit", message_id: eid, envelope: newEnv }));
              renderMessages(activeConvId);
              return;
            }
          }
        }
        ws.send(JSON.stringify({ type: "message:edit", message_id: eid, content: txt }));
      } else {
        const res = await apiFetch(`/v1/messages/${eid}`, {
          method: "PATCH",
          body: JSON.stringify({ content: txt }),
        });
        if (!res.ok) {
          const err = await res.json().catch(() => ({}));
          toast(err.detail || "Could not edit message", "error");
        }
      }
      return;
    }
    convInput.value = "";
    autoResizeTextarea(convInput);
    syncComposerActionButtons();
    try { localStorage.removeItem(DRAFT_PREFIX + activeConvId); } catch {}
    sendOptimisticMessage(activeConvId, txt);
  };

  document.getElementById("reply-bar-close").onclick = clearReplyTarget;
  document.getElementById("edit-bar-close").onclick = cancelEditMode;

  const pinnedJump = document.getElementById("conv-pinned-jump");
  if (pinnedJump) {
    pinnedJump.onclick = () => {
      const c = conversations.find((x) => x.id === activeConvId);
      const pins = (c && c.pinned_messages) || [];
      const p = pins[pinnedCycleIdx % Math.max(1, pins.length)];
      if (!p) return;
      const el = document.querySelector(`#conv-messages [data-msg-id="${p.id}"]`);
      if (el) {
        el.scrollIntoView({ behavior: "smooth", block: "center" });
        el.classList.add("msg-highlight");
        setTimeout(() => el.classList.remove("msg-highlight"), 1500);
      } else {
        toast("Scroll up to load that pinned message.", "info");
      }
    };
  }
  const pinnedNext = document.getElementById("conv-pinned-next");
  if (pinnedNext) {
    pinnedNext.onclick = () => {
      pinnedCycleIdx += 1;
      renderPinnedBar();
    };
  }
  const pinnedUnpin = document.getElementById("conv-pinned-unpin");
  if (pinnedUnpin) {
    pinnedUnpin.onclick = () => {
      const c = conversations.find((x) => x.id === activeConvId);
      const pins = (c && c.pinned_messages) || [];
      const p = pins[pinnedCycleIdx % Math.max(1, pins.length)];
      if (!p || !c) return;
      const prevPins = pins.slice();
      c.pinned_messages = pins.filter((x) => Number(x.id) !== Number(p.id));
      pinnedCycleIdx = 0;
      renderPinnedBar();
      showToast("Message unpinned", {
        type: "info",
        duration: 5000,
        actionLabel: "Undo",
        onAction: () => {
          c.pinned_messages = prevPins;
          renderPinnedBar();
          showToast("Pin restored", { type: "success" });
        },
        onExpire: async () => {
          const r = await apiFetch(`/v1/conversations/${c.id}/pins/${p.id}`, { method: "DELETE" });
          if (r.ok) {
            const res = await r.json();
            c.pinned_messages = res.pinned_messages || [];
            pinnedCycleIdx = 0;
            renderPinnedBar();
          } else {
            c.pinned_messages = prevPins;
            renderPinnedBar();
            showToast("Could not unpin message", { type: "error" });
          }
        },
      });
    };
  }
  const fwdClose = document.getElementById("forward-close");
  if (fwdClose) fwdClose.onclick = () => { document.getElementById("forward-modal").hidden = true; };
  const rdetClose = document.getElementById("rdet-close");
  if (rdetClose) rdetClose.onclick = () => { document.getElementById("reaction-details-modal").hidden = true; };
  const nickClose = document.getElementById("nick-close");
  if (nickClose) nickClose.onclick = () => { document.getElementById("nicknames-modal").hidden = true; };
  const srepClose = document.getElementById("srep-close");
  if (srepClose) srepClose.onclick = () => { document.getElementById("safety-report-modal").hidden = true; };

  groupsOrg = createGroupsOrgController({
    apiFetch,
    toast,
    applyAvatarEl,
    convDisplayName,
    getConversations: () => conversations,
    getContacts: () => contactsList,
    getCurrentUser: () => currentUser,
    getActiveConvId: () => activeConvId,
    refreshConversations,
    refreshContacts,
    openConversation,
    showDetailPane,
    renderChatList,
    updateConvHeader,
    resizeAvatarFile,
    openCreateGroupWizard,
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      document.getElementById("msg-ctx-menu").hidden = true;
      const rpop = document.getElementById("react-emoji-popover");
      if (rpop) rpop.hidden = true;
      const fwdModal = document.getElementById("forward-modal");
      if (fwdModal) fwdModal.hidden = true;
      const rdetModal = document.getElementById("reaction-details-modal");
      if (rdetModal) rdetModal.hidden = true;
      document.getElementById("delete-msg-modal").hidden = true;
      document.getElementById("msg-info-modal").hidden = true;
    }
  });
  document.addEventListener("click", (e) => {
    if (!e.target.closest("#msg-ctx-menu") && !e.target.closest(".msg-chevron")) {
      document.getElementById("msg-ctx-menu").hidden = true;
    }
    const rpop = document.getElementById("react-emoji-popover");
    if (rpop && !e.target.closest("#react-emoji-popover") && !e.target.closest(".msg-hover-react-btn")) {
      rpop.hidden = true;
    }
  });

  document.getElementById("msg-ctx-menu").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-mact]");
    if (!btn || !msgMenuTarget || btn.disabled) return;
    const msg = msgMenuTarget;
    document.getElementById("msg-ctx-menu").hidden = true;
    const act = btn.dataset.mact;
    if (act === "reply") setReplyTarget(msg);
    else if (act === "forward") openForwardModal(msg);
    else if (act === "pin") togglePinOnMessage(msg);
    else if (act === "copy") {
      navigator.clipboard?.writeText(msg.text || "");
      showToast("Message copied", { type: "success", duration: 2200 });
    } else if (act === "journey") {
      openPacketJourney(msg);
    } else if (act === "info") openMessageInfo(msg);
    else if (act === "edit") startEditMode(msg);
    else if (act === "delete") openDeleteModal(msg);
    else if (act === "report") {
      if (groupsOrg) {
        groupsOrg.openReportModal({
          targetUserId: msg.sender_id,
          conversationId: msg.conversation_id,
          messageId: msg.id,
          label: `message from ${msg.sender_display_label || msg.sender_display_name || msg.sender_username}`,
        });
      } else if (ws && ws.readyState === WebSocket.OPEN) {
        const payload = { type: "cmd", name: "report", target: String(msg.id), text: "reported" };
        if (msg.e2ee && msg.text && !msg._decryptFailed) {
          payload.evidence = String(msg.text).slice(0, 2000);
        }
        ws.send(JSON.stringify(payload));
        toast("Report submitted", "info");
      }
    }
  });

  document.getElementById("del-cancel-btn").onclick = () => {
    document.getElementById("delete-msg-modal").hidden = true;
  };
  document.getElementById("del-for-me-btn").onclick = () => {
    document.getElementById("delete-msg-modal").hidden = true;
    const target = deleteTargetMsg;
    if (!target) return;
    const cid = target.conversation_id;
    const list = convMessages.get(cid) || [];
    const idx = list.findIndex((m) => Number(m.id) === Number(target.id));
    if (idx >= 0) {
      list.splice(idx, 1);
      convMessages.set(cid, list);
      if (activeConvId === cid) renderMessages(cid);
    }
    showToast("Message removed for you", {
      type: "info",
      duration: 5000,
      actionLabel: "Undo",
      onAction: () => {
        const cur = convMessages.get(cid) || [];
        if (!cur.some((m) => Number(m.id) === Number(target.id))) {
          cur.splice(Math.min(Math.max(0, idx), cur.length), 0, target);
          convMessages.set(cid, cur);
          if (activeConvId === cid) renderMessages(cid);
        }
        showToast("Message restored", { type: "success" });
      },
      onExpire: async () => {
        if (ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: "message:delete", message_id: target.id, scope: "me" }));
        } else {
          await apiFetch(`/v1/messages/${target.id}?scope=me`, { method: "DELETE" });
        }
      },
    });
  };
  document.getElementById("del-for-all-btn").onclick = async () => {
    document.getElementById("delete-msg-modal").hidden = true;
    if (!deleteTargetMsg) return;
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: "message:unsend", message_id: deleteTargetMsg.id, scope: "all" }));
      toast("Message unsent for everyone", "info");
    } else {
      const r = await apiFetch(`/v1/messages/${deleteTargetMsg.id}?scope=all`, { method: "DELETE" });
      if (r.ok) toast("Message unsent for everyone", "info");
    }
  };
  document.getElementById("msg-info-close").onclick = () => {
    document.getElementById("msg-info-modal").hidden = true;
  };

  // Tabbed Expressive Picker: Emoji | Stickers | GIFs
  const emojiPopup = document.getElementById("conv-emoji-popup");
  const tabBar = document.createElement("div");
  tabBar.className = "expressive-tabs";
  const bodySlot = document.createElement("div");
  const emojiGrid = document.createElement("div");
  emojiGrid.style.cssText = "display:flex;flex-wrap:wrap;gap:4px;";
  for (const em of EMOJIS) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "emoji-btn";
    b.textContent = em;
    b.onclick = () => {
      convInput.value += em;
      autoResizeTextarea(convInput);
      syncComposerActionButtons();
      convInput.focus();
    };
    emojiGrid.appendChild(b);
  }
  const setExpTab = (tab) => {
    tabBar.querySelectorAll("button").forEach((btn) => btn.classList.toggle("active", btn.dataset.etab === tab));
    bodySlot.replaceChildren();
    if (tab === "emoji") {
      bodySlot.appendChild(emojiGrid);
    } else if (tab === "stickers") {
      const wrap = document.createElement("div");
      wrap.style.cssText = "max-height:240px;overflow-y:auto;width:280px;";
      bodySlot.appendChild(wrap);
      ensureRichMedia().then((rm) => {
        if (!rm) return;
        rm.renderStickerPicker(wrap, (st) => {
          sendRichMessage("sticker", `Sticker: ${st.label}`, { sticker_id: st.id, pack: st.pack, label: st.label });
          emojiPopup.hidden = true;
        });
      });
    } else if (tab === "gifs") {
      const wrap = document.createElement("div");
      wrap.style.cssText = "width:280px;";
      bodySlot.appendChild(wrap);
      ensureRichMedia().then((rm) => {
        if (!rm) return;
        rm.renderGifPicker(wrap, (gif) => {
          sendRichMessage("gif", `GIF: ${gif.title}`, {
            gif_id: gif.id,
            url: gif.url,
            preview_url: gif.preview_url || gif.url,
            title: gif.title,
            provider: gif.provider || "builtin",
          });
          emojiPopup.hidden = true;
        });
      });
    }
  };
  for (const [k, lbl] of [["emoji", "Emoji"], ["stickers", "Stickers"], ["gifs", "GIFs"]]) {
    const tb = document.createElement("button");
    tb.type = "button";
    tb.className = `expressive-tab ${k === "emoji" ? "active" : ""}`;
    tb.dataset.etab = k;
    tb.textContent = lbl;
    tb.onclick = () => setExpTab(k);
    tabBar.appendChild(tb);
  }
  emojiPopup.append(tabBar, bodySlot);
  setExpTab("emoji");
  document.getElementById("conv-emoji-btn").onclick = () => {
    emojiPopup.hidden = !emojiPopup.hidden;
    if (!emojiPopup.hidden) setExpTab("emoji");
  };

  // E2EE controller + UI bindings (Phase B)
  e2ee = createE2eeController({
    apiFetch,
    toast,
    onNeedBackupUnlock: (backup) => {
      pendingBackupUnlock = backup;
      document.getElementById("e2ee-unlock-err").hidden = true;
      document.getElementById("e2ee-unlock-pw").value = "";
      document.getElementById("e2ee-unlock-modal").hidden = false;
    },
  });

  document.getElementById("conv-accept-key-btn").onclick = async () => {
    const conv = conversations.find((x) => x.id === activeConvId);
    if (!conv || conv.type !== "dm" || !conv.other_user) return;
    await e2ee.acceptChangedPeerKey(conv.id, conv.other_user.id);
    toast("New security key accepted. Please verify the safety number.", "info");
    updateConvHeader();
  };

  document.getElementById("e2ee-unlock-form").onsubmit = async (e) => {
    e.preventDefault();
    const errEl = document.getElementById("e2ee-unlock-err");
    errEl.hidden = true;
    const pw = document.getElementById("e2ee-unlock-pw").value;
    try {
      await e2ee.restoreFromBackup(currentUser.id, pendingBackupUnlock, pw);
      document.getElementById("e2ee-unlock-modal").hidden = true;
      toast("Encryption keys restored from backup.", "success");
      refreshConversations();
    } catch {
      errEl.textContent = "Wrong password — could not decrypt key backup.";
      errEl.hidden = false;
    }
  };
  document.getElementById("e2ee-unlock-new").onclick = async () => {
    await e2ee.generateAndUploadNewIdentity(currentUser.id, null);
    document.getElementById("e2ee-unlock-modal").hidden = true;
    toast("Generated new encryption keypair for this device.", "warning");
    refreshConversations();
  };

  document.getElementById("enc-reset-form").onsubmit = async (e) => {
    e.preventDefault();
    const conf = document.getElementById("enc-reset-confirm").value.trim();
    if (conf !== "RESET") {
      toast('Type "RESET" to confirm resetting encryption keys.', "error");
      return;
    }
    const pw = document.getElementById("enc-reset-pw").value;
    await e2ee.generateAndUploadNewIdentity(currentUser.id, pw || null);
    document.getElementById("enc-reset-confirm").value = "";
    document.getElementById("enc-reset-pw").value = "";
    toast("Encryption keys reset. Contacts will see a security code change.", "warning");
    openSettingsView("settings");
  };

  document.getElementById("pj-close").onclick = () => {
    document.getElementById("packet-journey-modal").hidden = true;
  };

  // Lazy-load trigger for unified search dropdown when user focuses the search input
  document.getElementById("chat-list-search")?.addEventListener("focus", () => {
    ensurePrivacySync();
  }, { once: true });

  // Attachments & Voice module
  attachments = createAttachmentsController({
    apiFetch,
    apiUrl,
    toast,
    getWs: () => ws,
    getActiveConvId: () => activeConvId,
    getCurrentUser: () => currentUser,
    getConvMessages: () => convMessages,
    renderMessages,
    refreshConversations,
    getReplyTarget: () => replyToMsg,
    clearReplyTarget,
    getRichMedia: () => richMedia,
    ensureRichMedia,
  });
  attachments.init();

  // Profile & Settings forms
  document.getElementById("prof-avatar-file").onchange = async (e) => {
    const file = e.target.files && e.target.files[0];
    if (!file) return;
    pendingAvatarData = await resizeAvatarFile(file);
    applyAvatarEl(document.getElementById("prof-avatar-preview"), { ...currentUser, avatar_data: pendingAvatarData });
  };
  document.getElementById("prof-avatar-clear").onclick = () => {
    pendingAvatarData = null;
    applyAvatarEl(document.getElementById("prof-avatar-preview"), { ...currentUser, avatar_color: selectedAvatarColor, avatar_data: null });
  };
  document.getElementById("prof-copy-username").onclick = () => { navigator.clipboard?.writeText(document.getElementById("prof-username").value); toast("Username copied", "info"); };
  document.getElementById("prof-copy-invite").onclick = () => { navigator.clipboard?.writeText(document.getElementById("prof-invite").value); toast("Invite code copied", "info"); };
  document.getElementById("prof-regen-invite").onclick = async () => {
    const r = await apiFetch("/api/me/invite/regenerate", { method: "POST" });
    if (r.ok) { const d = await r.json(); document.getElementById("prof-invite").value = d.invite_code; currentUser.invite_code = d.invite_code; toast("Invite code regenerated", "success"); }
  };
  const profFormEl = document.getElementById("profile-form");
  bindClearErrorsOnInput(profFormEl);
  profFormEl.onsubmit = async (e) => {
    e.preventDefault();
    clearFormErrors(profFormEl);
    const dispEl = document.getElementById("prof-display");
    const fullEl = document.getElementById("prof-full");
    const aboutEl = document.getElementById("prof-about");
    const dispVal = dispEl.value.trim();
    const fullVal = fullEl.value.trim();
    const aboutVal = aboutEl.value.trim();
    let bad = false;
    if (!dispVal) { setFieldError(dispEl, "Display name is required."); bad = true; }
    else if (dispVal.length > 30) { setFieldError(dispEl, "Display name must be 30 characters or fewer."); bad = true; }
    if (!fullVal) { setFieldError(fullEl, "Full name is required."); bad = true; }
    else if (fullVal.length > 60) { setFieldError(fullEl, "Full name must be 60 characters or fewer."); bad = true; }
    if (aboutVal.length > 160) { setFieldError(aboutEl, "About must be 160 characters or fewer."); bad = true; }
    if (bad) return;

    const payload = {
      display_name: dispVal,
      full_name: fullVal,
      about: aboutVal,
      avatar_color: selectedAvatarColor,
    };
    if (pendingAvatarData !== undefined) payload.avatar_data = pendingAvatarData;
    const r = await apiFetch("/api/me", { method: "PATCH", body: JSON.stringify(payload) });
    if (r.ok) {
      currentUser = await r.json();
      pendingAvatarData = undefined;
      applyAvatarEl(document.getElementById("rail-avatar"), currentUser);
      applyAvatarEl(document.getElementById("list-avatar"), currentUser);
      showToast("Profile updated", { type: "success" });
    } else {
      const err = await r.json().catch(() => ({}));
      const detail = String(err.detail || "Could not update profile.");
      if (/display/i.test(detail)) setFieldError(dispEl, detail);
      else if (/full/i.test(detail)) setFieldError(fullEl, detail);
      else if (/about/i.test(detail)) setFieldError(aboutEl, detail);
      else showToast(detail, { type: "error" });
    }
  };

  document.getElementById("set-sound-toggle").onchange = (e) => {
    soundEnabled = e.target.checked;
    try { localStorage.setItem(SOUND_KEY, String(soundEnabled)); } catch {}
  };
  document.getElementById("set-notif-toggle").onchange = async (e) => {
    if (e.target.checked && "Notification" in window && Notification.permission === "default") {
      const perm = await Notification.requestPermission();
      if (perm !== "granted") e.target.checked = false;
    }
    notifEnabled = e.target.checked;
    try { localStorage.setItem(NOTIF_KEY, String(notifEnabled)); } catch {}
  };

  document.getElementById("privacy-form").onsubmit = async (e) => {
    e.preventDefault();
    const showActiveEl = document.getElementById("priv-show-active");
    const r = await apiFetch("/api/me/settings", {
      method: "PUT",
      body: JSON.stringify({
        last_seen_visibility: document.getElementById("priv-last-seen").value,
        who_can_message: document.getElementById("priv-who-msg").value,
        show_active: showActiveEl ? showActiveEl.checked : true,
        read_receipts: document.getElementById("priv-read-receipts").checked,
        discoverable: document.getElementById("priv-discoverable").checked,
      }),
    });
    if (r.ok) {
      toast("Privacy settings saved", "success");
      refreshConversations();
    }
  };

  document.getElementById("password-form").onsubmit = async (e) => {
    e.preventDefault();
    const r = await apiFetch("/api/me/change-password", {
      method: "POST",
      body: JSON.stringify({ old: document.getElementById("pw-old").value, new: document.getElementById("pw-new").value }),
    });
    if (r.ok) { document.getElementById("pw-old").value = ""; document.getElementById("pw-new").value = ""; toast("Password updated", "success"); openSettingsView("settings"); }
    else { const err = await r.json().catch(() => ({})); toast(err.detail || "Failed", "error"); }
  };
  document.getElementById("logout-all-btn").onclick = async () => { await apiFetch("/api/auth/logout-all", { method: "POST" }); doLogout("All sessions signed out."); };
  document.getElementById("delete-account-form").onsubmit = async (e) => {
    e.preventDefault();
    const r = await apiFetch("/api/me", { method: "DELETE", body: JSON.stringify({ username: document.getElementById("del-username").value.trim(), password: document.getElementById("del-password").value }) });
    if (r.ok) doLogout("Your account has been deleted.");
    else { const err = await r.json().catch(() => ({})); toast(err.detail || "Delete failed", "error"); }
  };
}

function openPacketJourney(msg) {
  const modal = document.getElementById("packet-journey-modal");
  const body = document.getElementById("pj-body");
  body.replaceChildren();

  const note = document.createElement("div");
  note.className = "e2ee-banner";
  note.style.margin = "0 0 8px";
  note.textContent = msg.e2ee
    ? "Server stored: ciphertext only (AES-256-GCM + per-message ratchet). The server never sees plaintext."
    : "Standard message (not DM E2EE — protected by Layer 1 TLS/WSS transport only).";
  body.appendChild(note);

  const grid = document.createElement("div");
  grid.className = "pj-grid";

  const left = document.createElement("div");
  left.className = "pj-box";
  const lh = document.createElement("strong");
  lh.textContent = "Decrypted Plaintext (on your device)";
  const lCode = document.createElement("div");
  lCode.className = "pj-code";
  lCode.textContent = msg.text || "";
  left.append(lh, lCode);

  const right = document.createElement("div");
  right.className = "pj-box";
  const rh = document.createElement("strong");
  rh.textContent = msg.e2ee ? "Wire Envelope (what server stores)" : "Message Payload";
  right.appendChild(rh);

  if (msg.e2ee && msg.envelope) {
    const env = msg.envelope;
    const crcVal = crc32Bytes(new TextEncoder().encode(env.ct || ""));
    const fields = [
      ["Version", `${env.e2ee} (ECDH P-256 + HKDF + AES-256-GCM)`],
      ["Ratchet index (n)", `${env.n} — advances chain key per message`],
      ["Sender Key ID", `${env.sender_key_id} — SHA-256 fingerprint of SPKI pubkey`],
      ["Nonce (96-bit)", `${env.nonce} (${Math.round((env.nonce.length * 3) / 4)} B random IV)`],
      ["Ciphertext size", `${env.ct.length} b64 chars (~${Math.round((env.ct.length * 3) / 4)} B incl. 16 B GCM tag)`],
      ["CRC32 (wire)", `0x${crcVal.toString(16).toUpperCase()}`],
    ];
    for (const [k, v] of fields) {
      const r = document.createElement("div");
      r.className = "pj-row";
      const sk = document.createElement("span"); sk.className = "muted"; sk.textContent = k;
      const sv = document.createElement("span"); sv.className = "mono"; sv.textContent = v;
      r.append(sk, sv);
      right.appendChild(r);
    }
    const ctBox = document.createElement("div");
    ctBox.className = "pj-code";
    ctBox.textContent = env.ct;
    right.appendChild(ctBox);
  } else {
    const raw = document.createElement("div");
    raw.className = "pj-code";
    raw.textContent = JSON.stringify({ id: msg.id, kind: msg.kind, text: msg.text }, null, 2);
    right.appendChild(raw);
  }

  grid.append(left, right);
  body.appendChild(grid);
  modal.hidden = false;
}

function openCreateGroupWizard() {
  const modal = document.getElementById("create-group-modal");
  const s1 = document.getElementById("cg-step-1");
  const s2 = document.getElementById("cg-step-2");
  const s3 = document.getElementById("cg-step-3");
  const prog = document.getElementById("cg-progress");
  const selectedIds = new Set();
  let chosenColor = 0;

  const setStep = (n) => {
    s1.hidden = n !== 1;
    s2.hidden = n !== 2;
    s3.hidden = n !== 3;
    const labels = ["", "Step 1 of 3 — Choose Members", "Step 2 of 3 — Name & Style", "Step 3 of 3 — Review & Create"];
    prog.textContent = labels[n];
  };

  function renderChipsAndMembers() {
    const chips = document.getElementById("cg-selected-chips");
    chips.replaceChildren();
    for (const uid of selectedIds) {
      const ct = contactsList.find((x) => x.user_id === uid);
      if (!ct) continue;
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "chip active";
      chip.textContent = `${ct.display_label} ✕`;
      chip.onclick = () => { selectedIds.delete(uid); renderChipsAndMembers(); };
      chips.appendChild(chip);
    }

    const q = document.getElementById("cg-member-search").value.trim().toLowerCase();
    const list = document.getElementById("cg-member-list");
    list.replaceChildren();
    for (const ct of contactsList) {
      if (q && !`${ct.display_label} ${ct.username}`.toLowerCase().includes(q)) continue;
      const row = document.createElement("label");
      row.className = "chat-list-row";
      const chk = document.createElement("input");
      chk.type = "checkbox";
      chk.checked = selectedIds.has(ct.user_id);
      chk.onchange = () => {
        if (chk.checked) selectedIds.add(ct.user_id);
        else selectedIds.delete(ct.user_id);
        renderChipsAndMembers();
      };
      const av = document.createElement("span");
      av.className = "avatar-circle";
      applyAvatarEl(av, ct);
      const nm = document.createElement("span");
      nm.textContent = `${ct.display_label} (@${ct.username})`;
      row.append(chk, av, nm);
      list.appendChild(row);
    }
  }

  const cp = document.getElementById("cg-color-picker");
  function renderCgColors() {
    cp.replaceChildren();
    AVATAR_GRADIENTS.forEach((grad, idx) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = `color-swatch ${chosenColor === idx ? "selected" : ""}`;
      b.style.backgroundImage = grad;
      b.onclick = () => { chosenColor = idx; renderCgColors(); };
      cp.appendChild(b);
    });
  }

  document.getElementById("cg-member-search").value = "";
  document.getElementById("cg-name").value = "";
  document.getElementById("cg-desc").value = "";
  document.getElementById("cg-member-search").oninput = renderChipsAndMembers;
  document.getElementById("cg-next-1").onclick = () => setStep(2);
  document.getElementById("cg-back-2").onclick = () => setStep(1);
  const cgNameEl = document.getElementById("cg-name");
  const cgDescEl = document.getElementById("cg-desc");
  clearFieldError(cgNameEl);
  clearFieldError(cgDescEl);
  cgNameEl.oninput = () => clearFieldError(cgNameEl);
  cgDescEl.oninput = () => clearFieldError(cgDescEl);
  document.getElementById("cg-next-2").onclick = () => {
    clearFieldError(cgNameEl);
    clearFieldError(cgDescEl);
    const nm = cgNameEl.value.trim();
    const ds = cgDescEl.value.trim();
    if (!nm) { setFieldError(cgNameEl, "Group name is required (1-40 characters)."); cgNameEl.focus(); return; }
    if (nm.length > 40) { setFieldError(cgNameEl, "Group name must be 40 characters or fewer."); cgNameEl.focus(); return; }
    if (ds.length > 200) { setFieldError(cgDescEl, "Description must be 200 characters or fewer."); cgDescEl.focus(); return; }
    const rev = document.getElementById("cg-review");
    rev.replaceChildren();
    const h = document.createElement("strong");
    h.textContent = nm;
    const d = document.createElement("div");
    d.className = "muted";
    d.textContent = ds || "No description";
    const mc = document.createElement("div");
    mc.style.marginTop = "6px";
    mc.textContent = `Members: ${selectedIds.size + 1} (including you)`;
    rev.append(h, d, mc);
    setStep(3);
  };
  document.getElementById("cg-back-3").onclick = () => setStep(2);
  document.getElementById("cg-create-btn").onclick = async () => {
    const r = await apiFetch("/api/groups", {
      method: "POST",
      body: JSON.stringify({
        name: cgNameEl.value.trim(),
        description: cgDescEl.value.trim(),
        member_ids: Array.from(selectedIds),
        avatar_color: chosenColor,
      }),
    });
    if (r.ok) {
      const res = await r.json();
      modal.hidden = true;
      showToast("Group created", { type: "success" });
      if (res.skipped && res.skipped.length) {
        showToast(`Skipped ${res.skipped.length} user(s) due to privacy/blocks.`, { type: "warning", duration: 4500 });
      }
      await refreshConversations();
      openConversation(res.group.id);
    } else {
      const err = await r.json().catch(() => ({}));
      const detail = String(err.detail || "Could not create group");
      setStep(2);
      setFieldError(cgNameEl, detail);
      showToast(detail, { type: "error" });
    }
  };

  renderChipsAndMembers();
  renderCgColors();
  setStep(1);
  modal.hidden = false;
}

async function openGroupInfoModal(groupId) {
  const modal = document.getElementById("group-info-modal");
  const body = document.getElementById("ginfo-body");
  body.replaceChildren();
  modal.hidden = false;

  const r = await apiFetch(`/v1/conversations/${groupId}`);
  if (!r.ok) { toast("Could not load group info", "error"); modal.hidden = true; return; }
  const g = await r.json();
  const isAdmin = g.my_role === "admin";
  const canEdit = isAdmin || !g.admins_edit_only;

  const av = document.createElement("div");
  av.className = "avatar-circle lg";
  av.style.margin = "0 auto";
  applyAvatarEl(av, g);
  body.appendChild(av);

  if (canEdit) {
    let pendingGroupAvatarUrl = undefined;
    const avRow = document.createElement("div");
    avRow.style.cssText = "display:flex;gap:8px;justify-content:center;align-items:center;flex-wrap:wrap;";
    const upLbl = document.createElement("label");
    upLbl.className = "btn";
    upLbl.style.cursor = "pointer";
    upLbl.textContent = "Change Photo";
    const upInp = document.createElement("input");
    upInp.type = "file";
    upInp.accept = "image/*";
    upInp.hidden = true;
    upInp.onchange = async (e) => {
      const f = e.target.files && e.target.files[0];
      if (!f) return;
      pendingGroupAvatarUrl = await resizeAvatarFile(f);
      applyAvatarEl(av, { ...g, avatar_data: pendingGroupAvatarUrl });
    };
    upLbl.appendChild(upInp);
    const clrAvBtn = document.createElement("button");
    clrAvBtn.type = "button";
    clrAvBtn.className = "btn btn-ghost";
    clrAvBtn.textContent = "Remove Photo";
    clrAvBtn.onclick = () => {
      pendingGroupAvatarUrl = "";
      applyAvatarEl(av, { ...g, avatar_data: null });
    };
    avRow.append(upLbl, clrAvBtn);
    body.appendChild(avRow);

    const nameInp = document.createElement("input");
    nameInp.type = "text"; nameInp.maxLength = 40; nameInp.value = g.title || g.name;
    const descInp = document.createElement("input");
    descInp.type = "text"; descInp.maxLength = 200; descInp.value = g.description || ""; descInp.placeholder = "Description";
    const saveBtn = document.createElement("button");
    saveBtn.type = "button"; saveBtn.className = "btn btn-primary"; saveBtn.textContent = "Save Info";
    saveBtn.onclick = async () => {
      const patchBody = { title: nameInp.value.trim(), description: descInp.value.trim() };
      if (pendingGroupAvatarUrl !== undefined) patchBody.avatar_url = pendingGroupAvatarUrl;
      const pr = await apiFetch(`/v1/conversations/${groupId}`, {
        method: "PATCH",
        body: JSON.stringify(patchBody),
      });
      if (pr.ok) {
        groupsOrg?.invalidateMemberCache(groupId);
        toast("Group updated", "success");
        openGroupInfoModal(groupId);
        refreshConversations();
      } else {
        const err = await pr.json().catch(() => ({}));
        toast(err.detail || "Could not update group", "error");
      }
    };
    body.append(nameInp, descInp, saveBtn);
  } else {
    const t = document.createElement("h3"); t.style.textAlign = "center"; t.textContent = g.title || g.name;
    const d = document.createElement("p"); d.className = "muted"; d.style.textAlign = "center"; d.textContent = g.description || "";
    body.append(t, d);
  }

  if (isAdmin) {
    const annLbl = document.createElement("label"); annLbl.className = "checkbox-row";
    const annChk = document.createElement("input"); annChk.type = "checkbox"; annChk.checked = Boolean(g.announce_only);
    annChk.onchange = async () => {
      await apiFetch(`/v1/conversations/${groupId}`, { method: "PATCH", body: JSON.stringify({ announce_only: annChk.checked }) });
      refreshConversations();
    };
    annLbl.append(annChk, document.createTextNode("Only admins can send messages"));

    const edLbl = document.createElement("label"); edLbl.className = "checkbox-row";
    const edChk = document.createElement("input"); edChk.type = "checkbox"; edChk.checked = Boolean(g.admins_edit_only);
    edChk.onchange = async () => {
      await apiFetch(`/v1/conversations/${groupId}`, { method: "PATCH", body: JSON.stringify({ admins_edit_only: edChk.checked }) });
    };
    edLbl.append(edChk, document.createTextNode("Only admins can edit group info"));
    body.append(annLbl, edLbl);
  }

  // Invite link + QR
  const invRow = document.createElement("div"); invRow.className = "pw-row";
  const invUrl = `${window.location.origin}/#/join/${g.invite_code}`;
  const invInp = document.createElement("input"); invInp.type = "text"; invInp.readOnly = true; invInp.value = invUrl;
  const invCopy = document.createElement("button"); invCopy.type = "button"; invCopy.className = "btn"; invCopy.textContent = "Copy";
  invCopy.onclick = () => { navigator.clipboard?.writeText(invUrl); showToast("Group invite link copied", { type: "success", duration: 2400 }); };
  const invQr = document.createElement("button"); invQr.type = "button"; invQr.className = "btn"; invQr.textContent = "QR";
  invQr.onclick = () => {
    document.getElementById("my-invite-link").value = invUrl;
    drawQrToCanvas(invUrl);
    document.getElementById("my-qr-regen").hidden = true;
    document.getElementById("my-invite-modal").hidden = false;
  };
  invRow.append(invInp, invCopy, invQr);
  body.appendChild(invRow);

  // Add members (for admins or allowed members)
  if (canEdit && contactsList.length > 0) {
    const existingIds = new Set(g.members.map((m) => m.user_id));
    const addable = contactsList.filter((ct) => !existingIds.has(ct.user_id));
    if (addable.length > 0) {
      const addRow = document.createElement("div"); addRow.className = "pw-row";
      const sel = document.createElement("select");
      for (const ct of addable) {
        const o = document.createElement("option");
        o.value = String(ct.user_id);
        o.textContent = `${ct.display_label} (@${ct.username})`;
        sel.appendChild(o);
      }
      const addB = document.createElement("button"); addB.type = "button"; addB.className = "btn btn-primary"; addB.textContent = "Add";
      addB.onclick = async () => {
        const ar = await apiFetch(`/v1/conversations/${groupId}/members`, {
          method: "POST",
          body: JSON.stringify({ user_ids: [Number(sel.value)] }),
        });
        if (ar.ok) { groupsOrg?.invalidateMemberCache(groupId); toast("Member added", "success"); openGroupInfoModal(groupId); }
      };
      addRow.append(sel, addB);
      body.appendChild(addRow);
    }
  }

  // Member list + Nicknames + Roles
  const mhRow = document.createElement("div");
  mhRow.style.cssText = "display:flex;justify-content:space-between;align-items:center;";
  const mh = document.createElement("strong"); mh.textContent = `Members (${g.members.length})`;
  const nickModalBtn = document.createElement("button");
  nickModalBtn.type = "button"; nickModalBtn.className = "btn btn-ghost"; nickModalBtn.textContent = "Nicknames";
  nickModalBtn.onclick = () => { modal.hidden = true; groupsOrg?.openNicknamesModal(g); };
  mhRow.append(mh, nickModalBtn);
  body.appendChild(mhRow);
  for (const m of g.members) {
    const mr = document.createElement("div"); mr.className = "session-row";
    const left = document.createElement("div");
    left.textContent = `${m.display_label} (@${m.username})${m.online ? " ●" : ""}`;
    mr.appendChild(left);
    const right = document.createElement("div"); right.style.cssText = "display:flex;gap:6px;align-items:center;";
    if (m.role === "admin") {
      const b = document.createElement("span"); b.className = "badge badge-primary"; b.textContent = "Admin";
      right.appendChild(b);
    }
    if (isAdmin && currentUser && m.user_id !== currentUser.id) {
      const roleBtn = document.createElement("button");
      roleBtn.type = "button"; roleBtn.className = "btn";
      roleBtn.textContent = m.role === "admin" ? "Demote" : "Make admin";
      roleBtn.onclick = async () => {
        const nextRole = m.role === "admin" ? "member" : "admin";
        const rr = await apiFetch(`/v1/conversations/${groupId}/members/${m.user_id}`, {
          method: "PATCH",
          body: JSON.stringify({ role: nextRole }),
        });
        if (rr.ok) { groupsOrg?.invalidateMemberCache(groupId); openGroupInfoModal(groupId); }
      };
      const rmBtn = document.createElement("button");
      rmBtn.type = "button"; rmBtn.className = "btn btn-danger"; rmBtn.textContent = "Remove";
      rmBtn.onclick = async () => {
        if (!confirm(`Remove ${m.display_label}?`)) return;
        const dr = await apiFetch(`/v1/conversations/${groupId}/members/${m.user_id}`, { method: "DELETE" });
        if (dr.ok) { groupsOrg?.invalidateMemberCache(groupId); openGroupInfoModal(groupId); }
      };
      right.append(roleBtn, rmBtn);
    }
    mr.appendChild(right);
    body.appendChild(mr);
  }

  const leaveBtn = document.createElement("button");
  leaveBtn.type = "button"; leaveBtn.className = "btn btn-danger"; leaveBtn.textContent = "Leave Group";
  leaveBtn.onclick = async () => {
    if (!confirm(`Leave ${g.title || g.name}?`)) return;
    const lr = await apiFetch(`/v1/conversations/${groupId}/members/${currentUser.id}`, { method: "DELETE" });
    if (lr.ok) {
      modal.hidden = true;
      activeConvId = null;
      showDetailPane("empty");
      refreshConversations();
    }
  };
  attachments?.renderMediaDrawerSection(body, groupId);
  body.appendChild(leaveBtn);
}

async function resolveAndPreviewGroupInvite(code) {
  const r = await apiFetch(`/api/group-invites/${encodeURIComponent(code)}`);
  if (!r.ok) { toast("Group invite link is invalid.", "error"); return; }
  const prev = await r.json();
  const modal = document.getElementById("group-join-modal");
  const body = document.getElementById("gjoin-body");
  body.replaceChildren();

  const av = document.createElement("div"); av.className = "avatar-circle lg"; applyAvatarEl(av, prev);
  const nm = document.createElement("h3"); nm.style.margin = "4px 0 0"; nm.textContent = prev.name;
  const ds = document.createElement("p"); ds.className = "muted"; ds.textContent = prev.description || "";
  const mc = document.createElement("div"); mc.className = "badge"; mc.textContent = `${prev.member_count} members`;
  const joinBtn = document.createElement("button"); joinBtn.type = "button"; joinBtn.className = "btn btn-primary"; joinBtn.textContent = "Join Group";
  joinBtn.onclick = async () => {
    const jr = await apiFetch(`/api/group-invites/${encodeURIComponent(code)}/join`, { method: "POST" });
    if (jr.ok) {
      const grp = await jr.json();
      modal.hidden = true;
      await refreshConversations();
      openConversation(grp.id);
    } else {
      const err = await jr.json().catch(() => ({}));
      toast(err.detail || "Could not join group", "error");
    }
  };
  body.append(av, nm, ds, mc, joinBtn);
  modal.hidden = false;
}

function initPolishAndShortcuts() {
  // In-chat search (Ctrl+F)
  const sBar = document.getElementById("conv-search-bar");
  const sInp = document.getElementById("conv-search-input");
  const sCnt = document.getElementById("conv-search-count");
  let matches = [];
  let matchIdx = -1;

  const highlightMatch = (idx) => {
    document.querySelectorAll("#conv-messages .msg-highlight").forEach((n) => n.classList.remove("msg-highlight"));
    if (!matches.length) { sCnt.textContent = "0/0"; return; }
    matchIdx = (idx + matches.length) % matches.length;
    sCnt.textContent = `${matchIdx + 1}/${matches.length}`;
    const el = matches[matchIdx];
    el.classList.add("msg-highlight");
    el.scrollIntoView({ behavior: "smooth", block: "center" });
  };

  const runInChatSearch = () => {
    const q = sInp.value.trim().toLowerCase();
    matches = [];
    if (q) {
      document.querySelectorAll("#conv-messages .msg-bubble-row[data-msg-id]").forEach((row) => {
        if ((row.textContent || "").toLowerCase().includes(q)) matches.push(row);
      });
    }
    highlightMatch(0);
  };

  document.getElementById("conv-search-btn").onclick = () => {
    sBar.hidden = !sBar.hidden;
    if (!sBar.hidden) sInp.focus();
    else document.querySelectorAll("#conv-messages .msg-highlight").forEach((n) => n.classList.remove("msg-highlight"));
  };
  document.getElementById("conv-search-close").onclick = () => {
    sBar.hidden = true;
    document.querySelectorAll("#conv-messages .msg-highlight").forEach((n) => n.classList.remove("msg-highlight"));
  };
  sInp.oninput = runInChatSearch;
  document.getElementById("conv-search-prev").onclick = () => highlightMatch(matchIdx - 1);
  document.getElementById("conv-search-next").onclick = () => highlightMatch(matchIdx + 1);

  // Ctrl+K Quick Jump
  const qjModal = document.getElementById("quick-jump-modal");
  const qjInp = document.getElementById("qj-input");
  const qjRes = document.getElementById("qj-results");
  const renderQuickJump = () => {
    const q = qjInp.value.trim().toLowerCase();
    qjRes.replaceChildren();
    for (const c of conversations) {
      const nm = convDisplayName(c);
      if (q && !nm.toLowerCase().includes(q)) continue;
      const b = document.createElement("button");
      b.type = "button"; b.className = "chat-list-row";
      b.textContent = `💬 ${nm}`;
      b.onclick = () => { qjModal.hidden = true; openConversation(c.id); };
      qjRes.appendChild(b);
    }
    for (const ct of contactsList) {
      if (q && !`${ct.display_label} ${ct.username}`.toLowerCase().includes(q)) continue;
      const b = document.createElement("button");
      b.type = "button"; b.className = "chat-list-row";
      b.textContent = `👤 ${ct.display_label} (@${ct.username})`;
      b.onclick = async () => {
        qjModal.hidden = true;
        const r = await apiFetch("/api/conversations/dm", { method: "POST", body: JSON.stringify({ user_id: ct.user_id }) });
        if (r.ok) { const dm = await r.json(); await refreshConversations(); openConversation(dm.id); }
      };
      qjRes.appendChild(b);
    }
  };
  document.getElementById("qj-close").onclick = () => { qjModal.hidden = true; };
  qjInp.oninput = renderQuickJump;

  const scModal = document.getElementById("shortcuts-modal");
  document.getElementById("sc-close").onclick = () => { scModal.hidden = true; };

  document.addEventListener("keydown", (e) => {
    if (!currentUser) return;
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      qjModal.hidden = false;
      qjInp.value = "";
      renderQuickJump();
      qjInp.focus();
    } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "f" && activeConvId !== null) {
      e.preventDefault();
      sBar.hidden = false;
      sInp.focus();
    } else if (e.altKey && (e.key === "ArrowUp" || e.key === "ArrowDown") && conversations.length > 0) {
      e.preventDefault();
      const idx = conversations.findIndex((c) => c.id === activeConvId);
      const next = e.key === "ArrowDown"
        ? conversations[(idx + 1) % conversations.length]
        : conversations[(idx - 1 + conversations.length) % conversations.length];
      if (next) openConversation(next.id);
    } else if (e.key === "?" && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName || "")) {
      scModal.hidden = !scModal.hidden;
    } else if (e.key === "Escape") {
      qjModal.hidden = true;
      scModal.hidden = true;
      sBar.hidden = true;
      document.getElementById("create-group-modal").hidden = true;
      document.getElementById("group-info-modal").hidden = true;
      document.getElementById("group-join-modal").hidden = true;
      document.getElementById("my-invite-modal").hidden = true;
      document.getElementById("invite-preview-modal").hidden = true;
      document.getElementById("contact-info-modal").hidden = true;
      document.getElementById("new-dm-modal").hidden = true;
      document.getElementById("delete-msg-modal").hidden = true;
      document.getElementById("msg-info-modal").hidden = true;
      document.getElementById("reaction-details-modal").hidden = true;
      document.getElementById("forward-modal").hidden = true;
      document.getElementById("nicknames-modal").hidden = true;
      document.getElementById("safety-report-modal").hidden = true;
      document.getElementById("img-editor-modal").hidden = true;
      document.getElementById("poll-create-modal").hidden = true;
      document.getElementById("location-modal").hidden = true;
      document.getElementById("note-modal").hidden = true;
      document.getElementById("note-reply-modal").hidden = true;
      document.getElementById("story-create-modal").hidden = true;
      document.getElementById("ephemeral-modal").hidden = true;
      ephemeral?.closeStoryViewer();
      attachments?.closeLightbox();
      if (!document.getElementById("scan-invite-modal").hidden) {
        stopScanCamera();
        document.getElementById("scan-invite-modal").hidden = true;
      }
    }
  });
}

function updatePollInState(poll) {
  if (!poll || !poll.id) return;
  const cid = Number(poll.conversation_id);
  const list = convMessages.get(cid) || [];
  let changed = false;
  for (const m of list) {
    if (m.kind === "poll" && m.poll && Number(m.poll.id) === Number(poll.id)) {
      m.poll = poll;
      changed = true;
      if (currentUser) localdb.putMessage(currentUser.id, m);
    }
  }
  if (changed && activeConvId === cid) renderMessages(cid, true);
}

function sendRichMessage(kind, text, metadata) {
  if (activeConvId === null || !currentUser) return;
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    toast("Offline — reconnect to send.", "warning");
    return;
  }
  const convId = activeConvId;
  const cmid = `rich-${kind}-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
  const replyId = replyToMsg ? replyToMsg.id : null;
  if (replyToMsg) clearReplyTarget();
  const payload = {
    type: "message:send",
    conversation_id: convId,
    client_msg_id: cmid,
    kind,
    content: text,
    text,
    metadata,
  };
  if (replyId) payload.reply_to_id = replyId;
  const optMsg = {
    id: null,
    conversation_id: convId,
    sender_id: currentUser.id,
    sender_username: currentUser.username,
    sender_display_name: currentUser.display_name,
    client_msg_id: cmid,
    kind,
    text,
    metadata,
    ts: Math.floor(Date.now() / 1000),
    tick: "sending",
  };
  const list = convMessages.get(convId) || [];
  list.push(optMsg);
  convMessages.set(convId, list);
  renderMessages(convId);
  ws.send(JSON.stringify(payload));
}

async function boot() {
  initTheme();
  syncThemeButtons();
  initAuthHandlers();
  initShellHandlers();
  initPolishAndShortcuts();

  const invMatch = window.location.hash.match(/#\/?invite\/([A-Za-z0-9_-]+)/);
  if (invMatch) {
    pendingInviteCode = invMatch[1];
    sessionStorage.setItem("netchat_pending_invite", pendingInviteCode);
  }
  const joinMatch = window.location.hash.match(/#\/?join\/([A-Za-z0-9_-]+)/);
  if (joinMatch) {
    pendingGroupCode = joinMatch[1];
    sessionStorage.setItem("netchat_pending_group", pendingGroupCode);
  }
  if (window.location.hash === "#signup") switchAuthTab("signup");
  else switchAuthTab("login");

  if (sessionToken) {
    try {
      const resp = await fetch(apiUrl("/api/auth/me"), { headers: { Authorization: `Bearer ${sessionToken}` } });
      if (resp.ok) { currentUser = await resp.json(); enterAppShell(); return; }
    } catch {}
    storeToken("", true);
  }
}

boot();
