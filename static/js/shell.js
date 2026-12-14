import { createAttachmentsController, crc32Bytes } from "/static/js/attachments.js";
import { createE2eeController } from "/static/js/e2ee.js";
import { apiUrl, initTheme, toast, toggleTheme, wsUrl } from "/static/js/ui.js";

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

let sessionToken = localStorage.getItem(SESSION_KEY) || sessionStorage.getItem(SESSION_KEY) || "";
let currentUser = null;
let ws = null;
let reconnectTimer = null;

// Conversations & messages state
let conversations = []; // ordered list from server
let convMessages = new Map(); // convId -> array of msgs (oldest -> newest)
let convHasMore = new Map(); // convId -> bool
let loadingOlder = false;
let activeConvId = null;
let outbox = new Map(); // client_msg_id -> msg obj
let typingState = new Map(); // convId -> timer
let lastTypingSentAt = 0;
let ctxTargetConv = null;
let replyToMsg = null;
let editingMsg = null;
let msgMenuTarget = null;
let deleteTargetMsg = null;
const ALLOWED_REACTIONS = ["👍", "❤️", "😂", "😮", "😢", "🙏"];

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
  if (!ts) return "offline";
  const d = new Date(ts * 1000);
  const t = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return `last seen ${fmtDayLabel(ts).toLowerCase()} at ${t}`;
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
  svg.setAttribute("stroke-width", "2.2");
  svg.setAttribute("class", `tick-svg ${status === "read" ? "tick-read" : ""}`);

  if (status === "pending") {
    const c = document.createElementNS("http://www.w3.org/2000/svg", "circle");
    c.setAttribute("cx", "12"); c.setAttribute("cy", "12"); c.setAttribute("r", "9");
    const p = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
    p.setAttribute("points", "12 7 12 12 15 14");
    svg.append(c, p);
  } else if (status === "sent") {
    const p = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
    p.setAttribute("points", "20 6 9 17 4 12");
    svg.appendChild(p);
  } else {
    const p1 = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
    p1.setAttribute("points", "18 6 7 17 2 12");
    const p2 = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
    p2.setAttribute("points", "22 10 13 19 11 17");
    svg.append(p1, p2);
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

  document.getElementById("login-form").onsubmit = async (e) => {
    e.preventDefault();
    const errEl = document.getElementById("login-error");
    const btn = document.getElementById("login-submit");
    errEl.hidden = true;
    btn.disabled = true;
    btn.textContent = "Logging in...";
    try {
      const resp = await fetch(apiUrl("/api/auth/login"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username: document.getElementById("login-username").value.trim(),
          password: document.getElementById("login-password").value,
        }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        errEl.textContent = data.retry_after
          ? `Too many failed attempts. Try again in ${data.retry_after}s.`
          : data.detail || "Invalid username or password";
        errEl.hidden = false;
        return;
      }
      const loginPw = document.getElementById("login-password").value;
      storeToken(data.token, document.getElementById("login-remember").checked);
      currentUser = data.user;
      document.getElementById("login-password").value = "";
      enterAppShell(loginPw);
    } finally {
      btn.disabled = false;
      btn.textContent = "Log in";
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

  document.getElementById("signup-form").onsubmit = async (e) => {
    e.preventDefault();
    const errEl = document.getElementById("signup-error");
    const btn = document.getElementById("signup-submit");
    errEl.hidden = true;
    btn.disabled = true;
    btn.textContent = "Creating account...";
    try {
      const resp = await fetch(apiUrl("/api/auth/register"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username: regUser.value.trim(),
          full_name: regFull.value.trim(),
          display_name: regDisp.value.trim(),
          password: document.getElementById("reg-password").value,
        }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        errEl.textContent = data.detail || "Registration failed";
        errEl.hidden = false;
        return;
      }
      const regPw = document.getElementById("reg-password").value;
      storeToken(data.token, true);
      currentUser = data.user;
      enterAppShell(regPw);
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

async function refreshConversations() {
  try {
    const resp = await apiFetch("/api/conversations");
    if (!resp.ok) return;
    conversations = await resp.json();
    renderChatList();
    updateTabUnreadTitle();
    if (activeConvId !== null) updateConvHeader();
  } catch {}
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

  for (const c of conversations) {
    if (listFilter === "archived" && !c.archived) continue;
    if (c.archived && listFilter !== "archived") continue;
    if (listFilter === "unread" && (!c.unread_count || c.unread_count <= 0)) continue;
    if (listFilter === "groups" && c.type !== "group") continue;
    const name = convDisplayName(c);
    if (q && !name.toLowerCase().includes(q)) continue;

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `chat-list-row ${activeConvId === c.id ? "active" : ""}`;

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
    prev.textContent = c.last_message ? `${c.last_message.sender_display_label || c.last_message.sender_username}: ${c.last_message.text}` : "No messages yet";
    botRow.appendChild(prev);

    if (c.pinned) {
      const pin = document.createElement("span");
      pin.textContent = "📌";
      botRow.appendChild(pin);
    }
    if (c.muted_until && (c.muted_until === 0 || c.muted_until > Date.now() / 1000)) {
      const mt = document.createElement("span");
      mt.textContent = "🔇";
      botRow.appendChild(mt);
    }
    if (c.unread_count > 0) {
      const badge = document.createElement("span");
      badge.className = "badge badge-primary";
      badge.textContent = String(c.unread_count);
      botRow.appendChild(badge);
    }

    mid.append(topRow, botRow);
    btn.append(avWrap, mid);
    btn.onclick = () => openConversation(c.id);
    btn.oncontextmenu = (e) => {
      e.preventDefault();
      openChatContextMenu(e.clientX, e.clientY, c);
    };
    container.appendChild(btn);
  }
}

function openChatContextMenu(x, y, conv) {
  ctxTargetConv = conv;
  const menu = document.getElementById("chat-ctx-menu");
  menu.style.left = `${Math.min(x, window.innerWidth - 180)}px`;
  menu.style.top = `${Math.min(y, window.innerHeight - 240)}px`;
  menu.hidden = false;
}

function updateConvHeader() {
  const c = conversations.find((x) => x.id === activeConvId);
  if (!c) return;
  applyAvatarEl(document.getElementById("conv-avatar"), c.type === "dm" && c.other_user ? c.other_user : c);
  document.getElementById("conv-title").textContent = convDisplayName(c);
  const pill = document.getElementById("conv-users-pill");
  if (c.type === "group") {
    pill.textContent = `${c.member_count || 0} members`;
    pill.hidden = false;
  } else {
    pill.hidden = true;
  }

  const sub = document.getElementById("conv-subtitle");
  if (typingState.has(c.id)) {
    sub.textContent = "typing...";
  } else if (c.type === "dm" && c.other_user) {
    sub.textContent = c.other_user.online ? "online" : fmtLastSeen(c.other_user.last_seen_at);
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
    compWrap.hidden = blocked;
  }
  const inp = document.getElementById("conv-input");
  const sbtn = document.getElementById("conv-send-btn");
  if (inp && sbtn) {
    inp.disabled = announceLocked;
    sbtn.disabled = announceLocked;
    inp.placeholder = announceLocked
      ? "Only group admins can send messages"
      : isDmE2ee
        ? "Type a message (encrypted)"
        : "Type a message...";
  }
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
  let lastSender = null;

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

  for (const m of list) {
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
      lastSender = null;
      const sysRow = document.createElement("div");
      sysRow.className = "msg-bubble-row sys";
      sysRow.textContent = m.text;
      box.appendChild(sysRow);
      continue;
    }

    const own = currentUser && m.sender_id === currentUser.id;
    const isGroup = conv && conv.type === "group";
    const isStreakStart = !own && lastSender !== m.sender_id;
    const row = document.createElement("div");
    row.className = `msg-bubble-row ${own ? "own" : ""}`;
    if (m.id) row.dataset.msgId = String(m.id);

    if (isStreakStart && isGroup) {
      const who = document.createElement("div");
      who.style.cssText = `font-size:11px;font-weight:700;color:${senderColor(m.sender_id)};margin-bottom:2px;`;
      who.textContent = m.sender_display_label || m.sender_display_name || m.sender_username || "user";
      row.appendChild(who);
    }
    lastSender = m.sender_id;

    if (m.blocked_sender && !m._revealed) {
      const colBtn = document.createElement("button");
      colBtn.type = "button";
      colBtn.className = "blocked-msg-collapse";
      colBtn.textContent = "Blocked user message, tap to show";
      colBtn.onclick = () => { m._revealed = true; renderMessages(convId); };
      row.appendChild(colBtn);
      box.appendChild(row);
      continue;
    }

    if (m.deleted) {
      const body = document.createElement("div");
      body.className = "msg-deleted-text";
      body.textContent = "🚫 This message was deleted";
      row.appendChild(body);
    } else {
      if (m.id) {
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

        // Long-press & swipe-right-to-reply on touch
        let lpTimer = null;
        let touchX0 = 0;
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
          if (dx > 60) setReplyTarget(m);
        }, { passive: true });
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

      if (m.kind === "file" || m._upload) {
        attachments?.renderAttachmentBubble(row, m, convId);
      } else {
        const body = document.createElement("div");
        body.textContent = m.text;
        row.appendChild(body);
      }
    }

    const foot = document.createElement("div");
    foot.className = "bubble-footer";
    if (m.edited_at && !m.deleted) {
      const ed = document.createElement("span");
      ed.textContent = "edited";
      foot.appendChild(ed);
    }
    const tSpan = document.createElement("span");
    tSpan.textContent = new Date((m.ts || Date.now() / 1000) * 1000).toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
    });
    foot.appendChild(tSpan);
    if (own && !m.deleted) {
      const st = m.tick || "pending";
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
        pill.onclick = () => {
          if (ws && ws.readyState === WebSocket.OPEN && m.id) {
            ws.send(JSON.stringify({ type: "msg_react", id: m.id, emoji }));
          }
        };
        rRow.appendChild(pill);
      }
      row.appendChild(rRow);
    }
    box.appendChild(row);
  }

  if (preserveScroll) {
    box.scrollTop = box.scrollHeight - prevHeight + prevTop;
  } else if (nearBottom || list.length <= 50) {
    box.scrollTop = box.scrollHeight;
  }
}

async function openConversation(convId) {
  // Save previous draft
  const input = document.getElementById("conv-input");
  if (activeConvId !== null) {
    try { localStorage.setItem(DRAFT_PREFIX + activeConvId, input.value); } catch {}
  }

  activeConvId = convId;
  try {
    input.value = localStorage.getItem(DRAFT_PREFIX + convId) || "";
    autoResizeTextarea(input);
  } catch {}

  showDetailPane("conv");
  updateConvHeader();
  renderChatList();

  const box = document.getElementById("conv-messages");
  if (!convMessages.has(convId)) {
    box.replaceChildren();
    for (let i = 0; i < 3; i++) {
      const sk = document.createElement("div");
      sk.className = "skeleton";
      sk.style.cssText = `width:${45 + i * 12}%;height:34px;margin-bottom:8px;`;
      box.appendChild(sk);
    }
    const resp = await apiFetch(`/api/conversations/${convId}/messages?limit=50`);
    if (resp.ok) {
      const rows = await resp.json(); // newest first
      convHasMore.set(convId, rows.length === 50);
      const ordered = rows.reverse();
      const conv = conversations.find((x) => x.id === convId);
      const peerId = conv && conv.type === "dm" && conv.other_user ? conv.other_user.id : null;
      const decrypted = [];
      for (const r of ordered) {
        decrypted.push(r.e2ee && peerId && e2ee ? await e2ee.decryptDmMessage(convId, peerId, r) : r);
      }
      convMessages.set(convId, decrypted);
    }
  }
  renderMessages(convId);

  const msgs = convMessages.get(convId) || [];
  const lastId = msgs.length ? msgs[msgs.length - 1].id : 0;
  if (lastId > 0) {
    markConversationRead(convId, lastId);
  }
  input.focus();
}

async function loadOlderMessages(convId) {
  if (loadingOlder || !convHasMore.get(convId)) return;
  const list = convMessages.get(convId) || [];
  if (!list.length) return;
  loadingOlder = true;
  try {
    const resp = await apiFetch(`/api/conversations/${convId}/messages?before_id=${list[0].id}&limit=50`);
    if (resp.ok) {
      const older = await resp.json();
      convHasMore.set(convId, older.length === 50);
      if (older.length > 0) {
        convMessages.set(convId, [...older.reverse(), ...list]);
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
    await apiFetch(`/api/conversations/${convId}/read`, {
      method: "POST",
      body: JSON.stringify({ up_to_id: upToId }),
    });
  } catch {}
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
  inp.focus();
}

function cancelEditMode() {
  if (!editingMsg) return;
  editingMsg = null;
  document.getElementById("edit-bar").hidden = true;
  const inp = document.getElementById("conv-input");
  inp.value = "";
  autoResizeTextarea(inp);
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
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "msg_react", id: msg.id, emoji: em }));
      }
    };
    reactBar.appendChild(b);
  }

  const own = currentUser && msg.sender_id === currentUser.id;
  const infoBtn = menu.querySelector('[data-mact="info"]');
  const editBtn = menu.querySelector('[data-mact="edit"]');
  const reportBtn = menu.querySelector('[data-mact="report"]');
  infoBtn.hidden = !own;
  reportBtn.hidden = own;
  editBtn.hidden = !own || msg.kind !== "text";
  const expired = (Date.now() / 1000 - msg.ts) > 15 * 60;
  editBtn.disabled = expired;
  editBtn.title = expired ? "Edit time is over" : "";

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

async function sendOptimisticMessage(convId, text, existingCmid = null) {
  const cmid = existingCmid || `w-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  const replyId = replyToMsg ? replyToMsg.id : null;
  const replyPrev = replyToMsg
    ? { id: replyToMsg.id, sender: replyToMsg.sender_display_name || replyToMsg.sender_username, text: (replyToMsg.text || "").slice(0, 100), deleted: false }
    : null;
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
    reply_to_id: replyId,
    reply_preview: replyPrev,
    ts: Math.floor(Date.now() / 1000),
    tick: "pending",
  };
  const list = convMessages.get(convId) || [];
  if (!existingCmid) {
    list.push(msgObj);
    convMessages.set(convId, list);
  } else {
    const found = list.find((m) => m.client_msg_id === cmid);
    if (found) found.tick = "pending";
  }
  outbox.set(cmid, { convId, text, envelope, reply_to: replyId });
  if (activeConvId === convId) renderMessages(convId);

  if (ws && ws.readyState === WebSocket.OPEN) {
    if (envelope) {
      const crc = crc32Bytes(new TextEncoder().encode(envelope.ct));
      ws.send(JSON.stringify({ type: "msg_send", conversation_id: convId, client_msg_id: cmid, envelope, crc, reply_to: replyId }));
    } else {
      ws.send(JSON.stringify({ type: "msg_send", conversation_id: convId, client_msg_id: cmid, text, reply_to: replyId }));
    }
  } else {
    const item = list.find((m) => m.client_msg_id === cmid);
    if (item) item.tick = "failed";
    if (activeConvId === convId) renderMessages(convId);
  }
}

function flushOutbox() {
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  for (const [cmid, entry] of outbox.entries()) {
    if (entry.envelope) {
      const crc = crc32Bytes(new TextEncoder().encode(entry.envelope.ct));
      ws.send(JSON.stringify({
        type: "msg_send",
        conversation_id: entry.convId,
        client_msg_id: cmid,
        envelope: entry.envelope,
        crc,
        reply_to: entry.reply_to || null,
      }));
    } else {
      ws.send(JSON.stringify({
        type: "msg_send",
        conversation_id: entry.convId,
        client_msg_id: cmid,
        text: entry.text,
        reply_to: entry.reply_to || null,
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
    ws.send(JSON.stringify({ type: "auth", token: sessionToken }));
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
      dot.classList.add("online");
      flushOutbox();
      attachments?.onWsReady();
      refreshConversations();
      return;
    }
    if (msg.type === "msg_ack") {
      outbox.delete(msg.client_msg_id);
      for (const [cid, list] of convMessages.entries()) {
        const target = list.find((m) => m.client_msg_id === msg.client_msg_id);
        if (target) {
          target.id = msg.id;
          target.ts = msg.ts;
          target.tick = msg.status;
          if (msg.attachment) target.attachment = msg.attachment;
          if (target._upload) delete target._upload;
          if (target.e2ee && e2ee) {
            e2ee.cacheOwnMessageId(msg.client_msg_id, msg.id, cid, target.text, target.reply_preview);
          }
          if (activeConvId === cid) renderMessages(cid);
          break;
        }
      }
      refreshConversations();
      return;
    }
    if (msg.type === "msg_new") {
      const cid = msg.conversation_id;
      const conv = conversations.find((x) => x.id === cid);
      const peerId = conv && conv.type === "dm" && conv.other_user ? conv.other_user.id : null;
      const finalMsg = msg.e2ee && peerId && e2ee ? await e2ee.decryptDmMessage(cid, peerId, msg) : msg;
      const list = convMessages.get(cid) || [];
      const existing = list.find((m) => m.id === finalMsg.id || (finalMsg.client_msg_id && m.client_msg_id === finalMsg.client_msg_id));
      if (existing) {
        Object.assign(existing, finalMsg);
        delete existing._upload;
      } else {
        list.push(finalMsg);
        convMessages.set(cid, list);
      }
      if (activeConvId === cid) {
        renderMessages(cid);
        if (currentUser && finalMsg.sender_id !== currentUser.id) {
          markConversationRead(cid, finalMsg.id);
        }
      } else if (currentUser && finalMsg.sender_id !== currentUser.id) {
        playNotifySound();
        maybeDesktopNotify(
          finalMsg.e2ee ? "NetChat" : (finalMsg.sender_display_name || finalMsg.sender_username),
          finalMsg.e2ee ? "New message" : finalMsg.text
        );
      }
      refreshConversations();
      return;
    }
    if (msg.type === "receipt") {
      const list = convMessages.get(msg.conversation_id) || [];
      const idSet = new Set(msg.message_ids || []);
      let changed = false;
      for (const m of list) {
        if (idSet.has(m.id)) {
          if (msg.status === "read" || m.tick !== "read") {
            m.tick = msg.status;
            changed = true;
          }
        }
      }
      if (changed && activeConvId === msg.conversation_id) renderMessages(msg.conversation_id);
      refreshConversations();
      return;
    }
    if (msg.type === "presence") {
      for (const c of conversations) {
        if (c.type === "dm" && c.other_user && c.other_user.id === msg.user_id) {
          c.other_user.online = Boolean(msg.online);
          c.other_user.last_seen_at = msg.last_seen;
        }
      }
      renderChatList();
      if (activeConvId !== null) updateConvHeader();
      return;
    }
    if (msg.type === "typing") {
      if (msg.on) {
        clearTimeout(typingState.get(msg.conversation_id));
        const t = setTimeout(() => {
          typingState.delete(msg.conversation_id);
          if (activeConvId === msg.conversation_id) updateConvHeader();
        }, 3000);
        typingState.set(msg.conversation_id, t);
      } else {
        clearTimeout(typingState.get(msg.conversation_id));
        typingState.delete(msg.conversation_id);
      }
      if (activeConvId === msg.conversation_id) updateConvHeader();
      return;
    }
    if (msg.type === "msg_edited") {
      const list = convMessages.get(msg.conversation_id) || [];
      const target = list.find((m) => m.id === msg.id);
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
          target.text = msg.text;
        }
        target.edited_at = msg.edited_at;
        if (activeConvId === msg.conversation_id) renderMessages(msg.conversation_id);
      }
      refreshConversations();
      return;
    }
    if (msg.type === "msg_deleted") {
      const list = convMessages.get(msg.conversation_id) || [];
      if (msg.scope === "me") {
        convMessages.set(msg.conversation_id, list.filter((m) => m.id !== msg.id));
      } else {
        const target = list.find((m) => m.id === msg.id);
        if (target) {
          target.deleted = true;
          target.text = "This message was deleted";
          target.reactions = { counts: {}, mine: null };
        }
      }
      if (activeConvId === msg.conversation_id) renderMessages(msg.conversation_id);
      refreshConversations();
      return;
    }
    if (msg.type === "reaction_update") {
      const list = convMessages.get(msg.conversation_id) || [];
      const target = list.find((m) => m.id === msg.id);
      if (target) {
        target.reactions = { counts: msg.counts || {}, mine: msg.mine || null };
        if (activeConvId === msg.conversation_id) renderMessages(msg.conversation_id);
      }
      return;
    }
    if (msg.type === "contact_updated" || msg.type === "block_updated") {
      refreshContacts();
      refreshConversations();
      return;
    }
    if (msg.type === "conversation_updated" || msg.type === "member_added") {
      refreshConversations();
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
  if (sessionToken) {
    fetch(apiUrl("/api/auth/logout"), {
      method: "POST",
      headers: { Authorization: `Bearer ${sessionToken}` },
    }).catch(() => {});
  }
  storeToken("", true);
  currentUser = null;
  activeConvId = null;
  if (reconnectTimer) clearTimeout(reconnectTimer);
  if (ws) { try { ws.close(); } catch {} ws = null; }
  document.getElementById("app-shell").hidden = true;
  document.getElementById("auth-view").hidden = false;
  switchAuthTab("login");
  if (msg) toast(msg, "info");
}

function enterAppShell(loginPassword = null) {
  document.getElementById("auth-view").hidden = true;
  document.getElementById("app-shell").hidden = false;
  applyAvatarEl(document.getElementById("rail-avatar"), currentUser);
  const isAdminOrMod = currentUser && (currentUser.role === "admin" || currentUser.role === "moderator");
  document.getElementById("rail-admin-link").hidden = !isAdminOrMod;
  showDetailPane("empty");
  e2ee?.initForUser(currentUser, loginPassword).then(() => {
    refreshConversations();
    if (activeConvId !== null) updateConvHeader();
  });
  refreshConversations();
  refreshContacts();
  connectChatWs();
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
      if (activeRail === "contacts") renderContactsList();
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

function openMyInviteModal() {
  if (!currentUser) return;
  const link = `${window.location.origin}/#/invite/${currentUser.invite_code}`;
  document.getElementById("my-invite-link").value = link;
  drawQrToCanvas(link);
  document.getElementById("my-qr-share").hidden = !navigator.share;
  document.getElementById("my-invite-modal").hidden = false;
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
  btns.style.cssText = "display:flex;gap:8px;margin-top:8px;";
  const addBtn = document.createElement("button");
  addBtn.type = "button";
  addBtn.className = "btn";
  addBtn.textContent = card.is_contact ? "In Contacts" : "Add contact";
  addBtn.disabled = Boolean(card.is_contact);
  addBtn.onclick = async () => {
    const r = await apiFetch("/api/contacts", { method: "POST", body: JSON.stringify({ user_id: card.id }) });
    if (r.ok) {
      addBtn.textContent = "In Contacts";
      addBtn.disabled = true;
      toast("Contact added", "success");
      refreshContacts();
    }
  };
  const msgBtn = document.createElement("button");
  msgBtn.type = "button";
  msgBtn.className = "btn btn-primary";
  msgBtn.textContent = "Message";
  msgBtn.onclick = async () => {
    const r = await apiFetch("/api/conversations/dm", { method: "POST", body: JSON.stringify({ user_id: card.id }) });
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
  btns.append(addBtn, msgBtn);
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

  body.append(av, labelEl, subEl, abEl, nickRow);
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
      if (typeof window.qrcode === "function") {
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
      }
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

function initShellHandlers() {
  document.querySelectorAll(".rail-btn[data-rail]").forEach((btn) => {
    btn.onclick = () => {
      document.querySelectorAll(".rail-btn[data-rail]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      const r = btn.dataset.rail;
      activeRail = r;
      if (r === "settings") {
        openSettingsView("settings");
      } else {
        document.getElementById("list-pane-title").textContent = r.charAt(0).toUpperCase() + r.slice(1);
        history.replaceState(null, "", `#${r}`);
        showDetailPane("empty");
        document.getElementById("chat-filter-chips").hidden = (r === "contacts");
        if (r === "contacts") renderContactsList();
        else renderChatList();
      }
    };
  });

  const avBtn = document.getElementById("rail-avatar-btn");
  const avMenu = document.getElementById("rail-avatar-menu");
  avBtn.onclick = () => {
    const open = avMenu.hidden;
    avMenu.hidden = !open;
    avBtn.setAttribute("aria-expanded", String(open));
  };
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".avatar-menu-wrap")) avMenu.hidden = true;
    if (!e.target.closest("#chat-ctx-menu")) document.getElementById("chat-ctx-menu").hidden = true;
    if (!e.target.closest(".conv-composer-wrap")) document.getElementById("conv-emoji-popup").hidden = true;
  });

  document.getElementById("menu-profile-btn").onclick = () => { avMenu.hidden = true; openSettingsView("profile"); };
  document.getElementById("menu-logout-btn").onclick = () => { avMenu.hidden = true; doLogout("Logged out."); };

  document.getElementById("chat-list-search").oninput = (e) => {
    listQuery = e.target.value;
    if (activeRail === "contacts") renderContactsList();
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

  // Context menu actions
  document.getElementById("chat-ctx-menu").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-ctx]");
    if (!btn || !ctxTargetConv) return;
    const conv = ctxTargetConv;
    document.getElementById("chat-ctx-menu").hidden = true;
    const act = btn.dataset.ctx;
    if (act === "pin") {
      await apiFetch(`/api/conversations/${conv.id}/me`, { method: "PATCH", body: JSON.stringify({ pinned: !conv.pinned }) });
    } else if (act === "archive") {
      await apiFetch(`/api/conversations/${conv.id}/me`, { method: "PATCH", body: JSON.stringify({ archived: !conv.archived }) });
    } else if (act === "mute8h") {
      await apiFetch(`/api/conversations/${conv.id}/me`, { method: "PATCH", body: JSON.stringify({ muted_until: Math.floor(Date.now() / 1000) + 8 * 3600 }) });
    } else if (act === "mute1w") {
      await apiFetch(`/api/conversations/${conv.id}/me`, { method: "PATCH", body: JSON.stringify({ muted_until: Math.floor(Date.now() / 1000) + 7 * 86400 }) });
    } else if (act === "muteForever") {
      const val = conv.muted_until === 0 ? null : 0;
      await apiFetch(`/api/conversations/${conv.id}/me`, { method: "PATCH", body: JSON.stringify({ muted_until: val }) });
    } else if (act === "read" && conv.last_message) {
      await markConversationRead(conv.id, conv.last_message.id);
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

      const addB = document.createElement("button");
      addB.type = "button";
      addB.className = "btn";
      addB.textContent = u.is_contact ? "Added" : "Add";
      addB.disabled = Boolean(u.is_contact);
      addB.onclick = async () => {
        const r = await apiFetch("/api/contacts", { method: "POST", body: JSON.stringify({ user_id: u.id }) });
        if (r.ok) { addB.textContent = "Added"; addB.disabled = true; toast("Contact added", "success"); refreshContacts(); }
      };

      const msgB = document.createElement("button");
      msgB.type = "button";
      msgB.className = "btn btn-primary";
      msgB.textContent = "Message";
      msgB.onclick = async () => {
        const r = await apiFetch("/api/conversations/dm", {
          method: "POST",
          body: JSON.stringify({ user_id: u.id }),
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
      row.append(av, info, addB, msgB);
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
    }
  });
  document.getElementById("new-dm-close").onclick = () => { dmModal.hidden = true; };
  dmSearch.oninput = () => { clearTimeout(dmSearchTimer); dmSearchTimer = setTimeout(searchDmUsers, 300); };

  // My Invite & QR handlers
  document.getElementById("my-qr-close").onclick = () => { document.getElementById("my-invite-modal").hidden = true; };
  document.getElementById("my-qr-copy").onclick = () => {
    navigator.clipboard?.writeText(document.getElementById("my-invite-link").value);
    toast("Invite link copied", "info");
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
  document.getElementById("conv-header-info-btn").onclick = () => {
    const c = conversations.find((x) => x.id === activeConvId);
    if (!c) return;
    if (c.type === "dm") openContactInfoModal(c);
    else if (c.type === "group") openGroupInfoModal(c.id);
  };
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

  // Composer: auto-grow, Enter to send, Shift+Enter newline, drafts, typing, emoji
  const convInput = document.getElementById("conv-input");
  convInput.oninput = () => {
    autoResizeTextarea(convInput);
    if (activeConvId !== null) {
      try { localStorage.setItem(DRAFT_PREFIX + activeConvId, convInput.value); } catch {}
      const now = Date.now();
      if (ws && ws.readyState === WebSocket.OPEN && now - lastTypingSentAt > 2000) {
        lastTypingSentAt = now;
        ws.send(JSON.stringify({ type: "typing", conversation_id: activeConvId, on: true }));
      }
    }
  };
  convInput.onkeydown = (e) => {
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
              ws.send(JSON.stringify({ type: "msg_edit", id: eid, envelope: newEnv }));
              renderMessages(activeConvId);
              return;
            }
          }
        }
        ws.send(JSON.stringify({ type: "msg_edit", id: eid, text: txt }));
      }
      return;
    }
    convInput.value = "";
    autoResizeTextarea(convInput);
    try { localStorage.removeItem(DRAFT_PREFIX + activeConvId); } catch {}
    sendOptimisticMessage(activeConvId, txt);
  };

  document.getElementById("reply-bar-close").onclick = clearReplyTarget;
  document.getElementById("edit-bar-close").onclick = cancelEditMode;

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      document.getElementById("msg-ctx-menu").hidden = true;
      document.getElementById("delete-msg-modal").hidden = true;
      document.getElementById("msg-info-modal").hidden = true;
    }
  });
  document.addEventListener("click", (e) => {
    if (!e.target.closest("#msg-ctx-menu") && !e.target.closest(".msg-chevron")) {
      document.getElementById("msg-ctx-menu").hidden = true;
    }
  });

  document.getElementById("msg-ctx-menu").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-mact]");
    if (!btn || !msgMenuTarget || btn.disabled) return;
    const msg = msgMenuTarget;
    document.getElementById("msg-ctx-menu").hidden = true;
    const act = btn.dataset.mact;
    if (act === "reply") setReplyTarget(msg);
    else if (act === "copy") {
      navigator.clipboard?.writeText(msg.text || "");
      toast("Message copied", "info");
    } else if (act === "journey") {
      openPacketJourney(msg);
    } else if (act === "info") openMessageInfo(msg);
    else if (act === "edit") startEditMode(msg);
    else if (act === "delete") openDeleteModal(msg);
    else if (act === "report") {
      if (ws && ws.readyState === WebSocket.OPEN) {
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
    if (deleteTargetMsg && ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: "msg_delete", id: deleteTargetMsg.id, scope: "me" }));
    }
  };
  document.getElementById("del-for-all-btn").onclick = () => {
    document.getElementById("delete-msg-modal").hidden = true;
    if (deleteTargetMsg && ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: "msg_delete", id: deleteTargetMsg.id, scope: "all" }));
      toast("Message deleted for everyone", "info");
    }
  };
  document.getElementById("msg-info-close").onclick = () => {
    document.getElementById("msg-info-modal").hidden = true;
  };

  // Emoji picker
  const emojiPopup = document.getElementById("conv-emoji-popup");
  for (const em of EMOJIS) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "emoji-btn";
    b.textContent = em;
    b.onclick = () => {
      convInput.value += em;
      autoResizeTextarea(convInput);
      convInput.focus();
    };
    emojiPopup.appendChild(b);
  }
  document.getElementById("conv-emoji-btn").onclick = () => { emojiPopup.hidden = !emojiPopup.hidden; };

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
  document.getElementById("profile-form").onsubmit = async (e) => {
    e.preventDefault();
    const payload = {
      display_name: document.getElementById("prof-display").value.trim(),
      full_name: document.getElementById("prof-full").value.trim(),
      about: document.getElementById("prof-about").value.trim(),
      avatar_color: selectedAvatarColor,
    };
    if (pendingAvatarData !== undefined) payload.avatar_data = pendingAvatarData;
    const r = await apiFetch("/api/me", { method: "PATCH", body: JSON.stringify(payload) });
    if (r.ok) { currentUser = await r.json(); pendingAvatarData = undefined; applyAvatarEl(document.getElementById("rail-avatar"), currentUser); toast("Profile updated", "success"); }
    else { const err = await r.json().catch(() => ({})); toast(err.detail || "Failed", "error"); }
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
    const r = await apiFetch("/api/me/settings", {
      method: "PUT",
      body: JSON.stringify({
        last_seen_visibility: document.getElementById("priv-last-seen").value,
        who_can_message: document.getElementById("priv-who-msg").value,
        read_receipts: document.getElementById("priv-read-receipts").checked,
        discoverable: document.getElementById("priv-discoverable").checked,
      }),
    });
    if (r.ok) toast("Privacy settings saved", "success");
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
  document.getElementById("cg-next-2").onclick = () => {
    const nm = document.getElementById("cg-name").value.trim();
    if (!nm) { toast("Enter a group name", "error"); return; }
    const rev = document.getElementById("cg-review");
    rev.replaceChildren();
    const h = document.createElement("strong");
    h.textContent = nm;
    const d = document.createElement("div");
    d.className = "muted";
    d.textContent = document.getElementById("cg-desc").value.trim() || "No description";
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
        name: document.getElementById("cg-name").value.trim(),
        description: document.getElementById("cg-desc").value.trim(),
        member_ids: Array.from(selectedIds),
        avatar_color: chosenColor,
      }),
    });
    if (r.ok) {
      const res = await r.json();
      modal.hidden = true;
      if (res.skipped && res.skipped.length) {
        toast(`Skipped ${res.skipped.length} user(s) due to privacy/blocks.`, "warning");
      }
      await refreshConversations();
      openConversation(res.group.id);
    } else {
      const err = await r.json().catch(() => ({}));
      toast(err.detail || "Could not create group", "error");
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

  const r = await apiFetch(`/api/groups/${groupId}`);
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
    const nameInp = document.createElement("input");
    nameInp.type = "text"; nameInp.maxLength = 40; nameInp.value = g.name;
    const descInp = document.createElement("input");
    descInp.type = "text"; descInp.maxLength = 200; descInp.value = g.description || ""; descInp.placeholder = "Description";
    const saveBtn = document.createElement("button");
    saveBtn.type = "button"; saveBtn.className = "btn btn-primary"; saveBtn.textContent = "Save Info";
    saveBtn.onclick = async () => {
      const pr = await apiFetch(`/api/groups/${groupId}`, {
        method: "PATCH",
        body: JSON.stringify({ name: nameInp.value.trim(), description: descInp.value.trim() }),
      });
      if (pr.ok) { toast("Group updated", "success"); openGroupInfoModal(groupId); refreshConversations(); }
    };
    body.append(nameInp, descInp, saveBtn);
  } else {
    const t = document.createElement("h3"); t.style.textAlign = "center"; t.textContent = g.name;
    const d = document.createElement("p"); d.className = "muted"; d.style.textAlign = "center"; d.textContent = g.description || "";
    body.append(t, d);
  }

  if (isAdmin) {
    const annLbl = document.createElement("label"); annLbl.className = "checkbox-row";
    const annChk = document.createElement("input"); annChk.type = "checkbox"; annChk.checked = Boolean(g.announce_only);
    annChk.onchange = async () => {
      await apiFetch(`/api/groups/${groupId}`, { method: "PATCH", body: JSON.stringify({ announce_only: annChk.checked }) });
      refreshConversations();
    };
    annLbl.append(annChk, document.createTextNode("Only admins can send messages"));

    const edLbl = document.createElement("label"); edLbl.className = "checkbox-row";
    const edChk = document.createElement("input"); edChk.type = "checkbox"; edChk.checked = Boolean(g.admins_edit_only);
    edChk.onchange = async () => {
      await apiFetch(`/api/groups/${groupId}`, { method: "PATCH", body: JSON.stringify({ admins_edit_only: edChk.checked }) });
    };
    edLbl.append(edChk, document.createTextNode("Only admins can edit group info"));
    body.append(annLbl, edLbl);
  }

  // Invite link + QR
  const invRow = document.createElement("div"); invRow.className = "pw-row";
  const invUrl = `${window.location.origin}/#/join/${g.invite_code}`;
  const invInp = document.createElement("input"); invInp.type = "text"; invInp.readOnly = true; invInp.value = invUrl;
  const invCopy = document.createElement("button"); invCopy.type = "button"; invCopy.className = "btn"; invCopy.textContent = "Copy";
  invCopy.onclick = () => { navigator.clipboard?.writeText(invUrl); toast("Group invite copied", "info"); };
  const invQr = document.createElement("button"); invQr.type = "button"; invQr.className = "btn"; invQr.textContent = "QR";
  invQr.onclick = () => {
    document.getElementById("my-invite-link").value = invUrl;
    drawQrToCanvas(invUrl);
    document.getElementById("my-qr-regen").hidden = true;
    document.getElementById("my-invite-modal").hidden = false;
  };
  invRow.append(invInp, invCopy, invQr);
  body.appendChild(invRow);

  // Add members (for admins)
  if (isAdmin && contactsList.length > 0) {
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
        const ar = await apiFetch(`/api/groups/${groupId}/members`, {
          method: "POST",
          body: JSON.stringify({ user_ids: [Number(sel.value)] }),
        });
        if (ar.ok) { toast("Member added", "success"); openGroupInfoModal(groupId); }
      };
      addRow.append(sel, addB);
      body.appendChild(addRow);
    }
  }

  // Member list
  const mh = document.createElement("strong"); mh.textContent = `Members (${g.members.length})`;
  body.appendChild(mh);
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
        const ep = m.role === "admin" ? "demote" : "promote";
        const rr = await apiFetch(`/api/groups/${groupId}/${ep}`, { method: "POST", body: JSON.stringify({ user_id: m.user_id }) });
        if (rr.ok) openGroupInfoModal(groupId);
      };
      const rmBtn = document.createElement("button");
      rmBtn.type = "button"; rmBtn.className = "btn btn-danger"; rmBtn.textContent = "Remove";
      rmBtn.onclick = async () => {
        if (!confirm(`Remove ${m.display_label}?`)) return;
        const dr = await apiFetch(`/api/groups/${groupId}/members/${m.user_id}`, { method: "DELETE" });
        if (dr.ok) openGroupInfoModal(groupId);
      };
      right.append(roleBtn, rmBtn);
    }
    mr.appendChild(right);
    body.appendChild(mr);
  }

  const leaveBtn = document.createElement("button");
  leaveBtn.type = "button"; leaveBtn.className = "btn btn-danger"; leaveBtn.textContent = "Leave Group";
  leaveBtn.onclick = async () => {
    if (!confirm(`Leave ${g.name}?`)) return;
    const lr = await apiFetch(`/api/groups/${groupId}/members/${currentUser.id}`, { method: "DELETE" });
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
      attachments?.closeLightbox();
      if (!document.getElementById("scan-invite-modal").hidden) {
        stopScanCamera();
        document.getElementById("scan-invite-modal").hidden = true;
      }
    }
  });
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
