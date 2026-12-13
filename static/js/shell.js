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
    return c.other_user.display_name || `@${c.other_user.username}`;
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
      storeToken(data.token, document.getElementById("login-remember").checked);
      currentUser = data.user;
      document.getElementById("login-password").value = "";
      enterAppShell();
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
      storeToken(data.token, true);
      currentUser = data.user;
      enterAppShell();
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

  for (const c of conversations) {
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
    prev.textContent = c.last_message ? `${c.last_message.sender_username}: ${c.last_message.text}` : "No messages yet";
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

    const own = currentUser && m.sender_id === currentUser.id;
    const row = document.createElement("div");
    row.className = `msg-bubble-row ${own ? "own" : ""}`;
    if (m.id) row.dataset.msgId = String(m.id);

    if (!own && lastSender !== m.sender_id) {
      const who = document.createElement("div");
      who.style.cssText = "font-size:11px;font-weight:700;color:var(--accent);margin-bottom:2px;";
      who.textContent = m.sender_display_name || m.sender_username || "user";
      row.appendChild(who);
    }
    lastSender = m.sender_id;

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

      const body = document.createElement("div");
      body.textContent = m.text;
      row.appendChild(body);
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
      convMessages.set(convId, rows.reverse());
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

function sendOptimisticMessage(convId, text, existingCmid = null) {
  const cmid = existingCmid || `w-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  const replyId = replyToMsg ? replyToMsg.id : null;
  const replyPrev = replyToMsg
    ? { id: replyToMsg.id, sender: replyToMsg.sender_display_name || replyToMsg.sender_username, text: replyToMsg.text.slice(0, 100), deleted: false }
    : null;
  clearReplyTarget();

  const msgObj = {
    id: null,
    conversation_id: convId,
    sender_id: currentUser.id,
    sender_username: currentUser.username,
    sender_display_name: currentUser.display_name,
    client_msg_id: cmid,
    kind: "text",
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
  outbox.set(cmid, { convId, text, reply_to: replyId });
  if (activeConvId === convId) renderMessages(convId);

  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: "msg_send", conversation_id: convId, client_msg_id: cmid, text, reply_to: replyId }));
  } else {
    const item = list.find((m) => m.client_msg_id === cmid);
    if (item) item.tick = "failed";
    if (activeConvId === convId) renderMessages(convId);
  }
}

function flushOutbox() {
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  for (const [cmid, entry] of outbox.entries()) {
    ws.send(JSON.stringify({
      type: "msg_send",
      conversation_id: entry.convId,
      client_msg_id: cmid,
      text: entry.text,
      reply_to: entry.reply_to || null,
    }));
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
  ws.onmessage = (ev) => {
    let msg;
    try { msg = JSON.parse(ev.data); } catch { return; }
    if (msg.type === "ping") {
      ws.send(JSON.stringify({ type: "pong", id: msg.id }));
      return;
    }
    if (msg.type === "ready") {
      dot.classList.add("online");
      flushOutbox();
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
          if (activeConvId === cid) renderMessages(cid);
          break;
        }
      }
      refreshConversations();
      return;
    }
    if (msg.type === "msg_new") {
      const cid = msg.conversation_id;
      const list = convMessages.get(cid) || [];
      if (!list.some((m) => m.id === msg.id || m.client_msg_id === msg.client_msg_id)) {
        list.push(msg);
        convMessages.set(cid, list);
      }
      if (activeConvId === cid) {
        renderMessages(cid);
        if (currentUser && msg.sender_id !== currentUser.id) {
          markConversationRead(cid, msg.id);
        }
      } else if (currentUser && msg.sender_id !== currentUser.id) {
        playNotifySound();
        maybeDesktopNotify(msg.sender_display_name || msg.sender_username, msg.text);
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
        target.text = msg.text;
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
    const [privResp, sessResp] = await Promise.all([
      apiFetch("/api/me/settings"),
      apiFetch("/api/auth/sessions"),
    ]);
    if (privResp.ok) {
      const p = await privResp.json();
      document.getElementById("priv-last-seen").value = p.last_seen_visibility;
      document.getElementById("priv-who-msg").value = p.who_can_message;
      document.getElementById("priv-read-receipts").checked = Boolean(p.read_receipts);
      document.getElementById("priv-discoverable").checked = Boolean(p.discoverable);
    }
    if (sessResp.ok) renderSessions(await sessResp.json());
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

function enterAppShell() {
  document.getElementById("auth-view").hidden = true;
  document.getElementById("app-shell").hidden = false;
  applyAvatarEl(document.getElementById("rail-avatar"), currentUser);
  const isAdminOrMod = currentUser && (currentUser.role === "admin" || currentUser.role === "moderator");
  document.getElementById("rail-admin-link").hidden = !isAdminOrMod;
  showDetailPane("empty");
  refreshConversations();
  connectChatWs();
  if (window.location.hash === "#profile") openSettingsView("profile");
  else if (window.location.hash === "#settings") openSettingsView("settings");
}

function initShellHandlers() {
  document.querySelectorAll(".rail-btn[data-rail]").forEach((btn) => {
    btn.onclick = () => {
      document.querySelectorAll(".rail-btn[data-rail]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      const r = btn.dataset.rail;
      if (r === "settings") {
        openSettingsView("settings");
      } else {
        document.getElementById("list-pane-title").textContent = r.charAt(0).toUpperCase() + r.slice(1);
        history.replaceState(null, "", `#${r}`);
        showDetailPane("empty");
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

  document.getElementById("chat-list-search").oninput = (e) => { listQuery = e.target.value; renderChatList(); };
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

  // New DM modal
  const dmModal = document.getElementById("new-dm-modal");
  const dmSearch = document.getElementById("new-dm-search");
  const dmResults = document.getElementById("new-dm-results");
  async function searchDmUsers() {
    const resp = await apiFetch(`/api/users/search?q=${encodeURIComponent(dmSearch.value.trim())}`);
    if (!resp.ok) return;
    const users = await resp.json();
    dmResults.replaceChildren();
    for (const u of users) {
      const row = document.createElement("button");
      row.type = "button";
      row.className = "chat-list-row";
      const av = document.createElement("span");
      av.className = "avatar-circle";
      applyAvatarEl(av, u);
      const info = document.createElement("div");
      const nm = document.createElement("strong");
      nm.textContent = `${u.display_name} (@${u.username})`;
      const ab = document.createElement("div");
      ab.className = "muted";
      ab.style.fontSize = "12px";
      ab.textContent = u.about || "";
      info.append(nm, ab);
      row.append(av, info);
      row.onclick = async () => {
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
      dmResults.appendChild(row);
    }
  }
  document.getElementById("new-chat-btn").onclick = () => { dmModal.hidden = false; searchDmUsers(); dmSearch.focus(); };
  document.getElementById("new-dm-close").onclick = () => { dmModal.hidden = true; };
  dmSearch.oninput = searchDmUsers;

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
  document.getElementById("conv-form").onsubmit = (e) => {
    e.preventDefault();
    if (activeConvId === null) return;
    const txt = convInput.value.trim();
    if (!txt) return;
    if (editingMsg) {
      const eid = editingMsg.id;
      cancelEditMode();
      if (ws && ws.readyState === WebSocket.OPEN) {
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
    } else if (act === "info") openMessageInfo(msg);
    else if (act === "edit") startEditMode(msg);
    else if (act === "delete") openDeleteModal(msg);
    else if (act === "report") {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "cmd", name: "report", target: String(msg.id), text: "reported" }));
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

  // Attach file
  const fileInp = document.getElementById("conv-file-input");
  document.getElementById("conv-attach-btn").onclick = () => fileInp.click();
  fileInp.onchange = () => {
    const f = fileInp.files && fileInp.files[0];
    if (f && activeConvId !== null) {
      sendOptimisticMessage(activeConvId, `📎 Shared file: ${f.name} (${Math.ceil(f.size / 1024)} KB)`);
    }
    fileInp.value = "";
  };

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

async function boot() {
  initTheme();
  syncThemeButtons();
  initAuthHandlers();
  initShellHandlers();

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
