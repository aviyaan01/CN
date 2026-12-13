import { apiUrl, initTheme, toast, toggleTheme, wsUrl } from "/static/js/ui.js";

const SESSION_KEY = "netchat_user_token";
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

let sessionToken = localStorage.getItem(SESSION_KEY) || sessionStorage.getItem(SESSION_KEY) || "";
let currentUser = null;
let ws = null;
let currentRoom = "general";
let activeConv = null; // null shows empty state
let knownRooms = new Map([["general", { unread: 0, online: 0, messages: [] }]]);
let usernameAvailable = false;
let displayEditedManually = false;
let pendingAvatarData = undefined; // undefined = unchanged, null = cleared, string = dataURL
let selectedAvatarColor = 0;
let listFilter = "all";
let listQuery = "";

function storeToken(token, remember) {
  sessionToken = token;
  localStorage.removeItem(SESSION_KEY);
  sessionStorage.removeItem(SESSION_KEY);
  if (token) {
    (remember ? localStorage : sessionStorage).setItem(SESSION_KEY, token);
  }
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

function applyAvatarEl(el, user) {
  if (!el || !user) return;
  if (user.avatar_data) {
    el.style.backgroundImage = `url(${user.avatar_data})`;
    el.textContent = "";
  } else {
    el.style.backgroundImage = AVATAR_GRADIENTS[Number(user.avatar_color || 0) % AVATAR_GRADIENTS.length];
    const name = user.display_name || user.username || "?";
    el.textContent = name.slice(0, 2).toUpperCase();
  }
}

// --- Auth View Logic ---
function switchAuthTab(tab) {
  const isLogin = tab !== "signup";
  document.getElementById("tab-login").classList.toggle("active", isLogin);
  document.getElementById("tab-signup").classList.toggle("active", !isLogin);
  document.getElementById("tab-login").setAttribute("aria-selected", String(isLogin));
  document.getElementById("tab-signup").setAttribute("aria-selected", String(!isLogin));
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
  document.getElementById("auth-theme-btn").onclick = () => {
    toggleTheme();
    syncThemeButtons();
  };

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
    if (!val) {
      regHint.hidden = true;
      return;
    }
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
  regFull.oninput = () => {
    if (!displayEditedManually) regDisp.value = regFull.value.slice(0, 30);
    validateSignupState();
  };
  regDisp.oninput = () => {
    displayEditedManually = regDisp.value.trim().length > 0;
    validateSignupState();
  };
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

// --- Shell & WebSocket ---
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

function renderChatList() {
  const container = document.getElementById("chat-list-items");
  container.replaceChildren();
  const q = listQuery.trim().toLowerCase();

  for (const [roomName, info] of knownRooms.entries()) {
    if (listFilter === "unread" && info.unread === 0) continue;
    if (q && !roomName.toLowerCase().includes(q)) continue;

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `chat-list-row ${activeConv === roomName ? "active" : ""}`;

    const av = document.createElement("span");
    av.className = "avatar-circle";
    av.style.backgroundImage = AVATAR_GRADIENTS[0];
    av.textContent = "#";

    const meta = document.createElement("div");
    meta.style.cssText = "flex:1;min-width:0;";
    const title = document.createElement("div");
    title.style.fontWeight = "600";
    title.textContent = `#${roomName}`;
    const sub = document.createElement("div");
    sub.className = "muted";
    sub.style.cssText = "font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;";
    const last = info.messages[info.messages.length - 1];
    sub.textContent = last ? `${last.from || "system"}: ${last.text}` : `${info.online} online`;
    meta.append(title, sub);

    btn.append(av, meta);
    if (info.unread > 0) {
      const badge = document.createElement("span");
      badge.className = "badge badge-primary";
      badge.textContent = String(info.unread);
      btn.appendChild(badge);
    }
    btn.onclick = () => openConversation(roomName);
    container.appendChild(btn);
  }
}

function appendConvMessage(roomName, item) {
  const info = knownRooms.get(roomName) || { unread: 0, online: 0, messages: [] };
  info.messages.push(item);
  if (info.messages.length > 200) info.messages.shift();
  if (activeConv !== roomName && !item.history) info.unread += 1;
  knownRooms.set(roomName, info);
  renderChatList();
  if (activeConv === roomName) renderConversationMessages(roomName);
}

function renderConversationMessages(roomName) {
  const box = document.getElementById("conv-messages");
  box.replaceChildren();
  const info = knownRooms.get(roomName);
  if (!info) return;
  for (const m of info.messages) {
    const div = document.createElement("div");
    if (m.system) {
      div.className = "msg-bubble-row sys";
      div.textContent = m.text;
    } else {
      const own = currentUser && m.from === currentUser.username;
      div.className = `msg-bubble-row ${own ? "own" : ""}`;
      if (!own) {
        const who = document.createElement("div");
        who.style.cssText = "font-size:11px;font-weight:700;color:var(--accent);";
        who.textContent = m.from;
        div.appendChild(who);
      }
      const txt = document.createElement("div");
      txt.textContent = m.text;
      div.appendChild(txt);
    }
    box.appendChild(div);
  }
  box.scrollTop = box.scrollHeight;
}

function openConversation(roomName) {
  activeConv = roomName;
  if (!knownRooms.has(roomName)) {
    knownRooms.set(roomName, { unread: 0, online: 0, messages: [] });
  }
  const info = knownRooms.get(roomName);
  info.unread = 0;
  if (roomName !== currentRoom && ws && ws.readyState === WebSocket.OPEN) {
    currentRoom = roomName;
    ws.send(JSON.stringify({ type: "join", room: roomName }));
  }
  document.getElementById("conv-title").textContent = `#${roomName}`;
  document.getElementById("conv-users-pill").textContent = `${info.online} online`;
  renderChatList();
  renderConversationMessages(roomName);
  showDetailPane("conv");
  document.getElementById("conv-input").focus();
}

function connectChatWs() {
  if (!sessionToken) return;
  if (ws) { try { ws.close(); } catch {} }
  const dot = document.getElementById("ws-conn-dot");
  dot.classList.remove("online");

  ws = new WebSocket(wsUrl("/ws"));
  ws.onopen = () => {
    ws.send(JSON.stringify({ type: "auth", token: sessionToken }));
  };
  ws.onclose = () => {
    dot.classList.remove("online");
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
      return;
    }
    if (msg.type === "users") {
      const rm = msg.room || currentRoom;
      const info = knownRooms.get(rm) || { unread: 0, online: 0, messages: [] };
      info.online = Array.isArray(msg.users) ? msg.users.length : 0;
      knownRooms.set(rm, info);
      if (activeConv === rm) {
        document.getElementById("conv-users-pill").textContent = `${info.online} online`;
      }
      renderChatList();
      return;
    }
    if (msg.type === "chat") {
      appendConvMessage(msg.room || currentRoom, {
        from: msg.from || "system",
        text: msg.text || "",
        system: Boolean(msg.system),
        history: Boolean(msg.history),
      });
      return;
    }
    if (msg.type === "join" || msg.type === "leave") {
      const verb = msg.type === "join" ? "joined" : "left";
      appendConvMessage(msg.room || currentRoom, {
        system: true,
        text: `${msg.user} ${verb} #${msg.room || currentRoom}`,
      });
      return;
    }
    if (msg.type === "error") {
      toast(msg.text || "Error", "error");
    }
  };
}

// --- Profile & Settings ---
async function openSettingsView(focusTab = "settings") {
  activeConv = null;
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
    if (sessResp.ok) {
      renderSessions(await sessResp.json());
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
        if (r.ok) {
          toast("Session logged out", "info");
          openSettingsView("settings");
        }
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
    await new Promise((resolve, reject) => {
      img.onload = resolve;
      img.onerror = reject;
      img.src = url;
    });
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
  renderChatList();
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
        document.getElementById("list-pane-title").textContent =
          r.charAt(0).toUpperCase() + r.slice(1);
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
  });
  document.getElementById("menu-profile-btn").onclick = () => {
    avMenu.hidden = true;
    openSettingsView("profile");
  };
  document.getElementById("menu-logout-btn").onclick = () => {
    avMenu.hidden = true;
    doLogout("Logged out.");
  };

  document.getElementById("chat-list-search").oninput = (e) => {
    listQuery = e.target.value;
    renderChatList();
  };
  document.getElementById("chat-filter-chips").addEventListener("click", (e) => {
    const chip = e.target.closest(".chip");
    if (!chip) return;
    document.querySelectorAll("#chat-filter-chips .chip").forEach((c) => c.classList.remove("active"));
    chip.classList.add("active");
    listFilter = chip.dataset.filter;
    renderChatList();
  });

  document.getElementById("new-chat-btn").onclick = () => {
    const room = prompt("Enter room name to join or create (1-20 chars):", "general");
    if (room && room.trim()) openConversation(room.trim());
  };

  document.getElementById("conv-back-btn").onclick = () => {
    activeConv = null;
    showDetailPane("empty");
  };
  document.getElementById("settings-back-btn").onclick = () => showDetailPane("empty");
  document.getElementById("settings-theme-btn").onclick = () => {
    toggleTheme();
    syncThemeButtons();
  };

  document.getElementById("conv-form").onsubmit = (e) => {
    e.preventDefault();
    const inp = document.getElementById("conv-input");
    const txt = inp.value.trim();
    if (!txt || !ws || ws.readyState !== WebSocket.OPEN) return;
    ws.send(JSON.stringify({ type: "chat", text: txt }));
    inp.value = "";
  };

  // Profile & Settings forms
  document.getElementById("prof-avatar-file").onchange = async (e) => {
    const file = e.target.files && e.target.files[0];
    if (!file) return;
    pendingAvatarData = await resizeAvatarFile(file);
    applyAvatarEl(document.getElementById("prof-avatar-preview"), {
      ...currentUser,
      avatar_data: pendingAvatarData,
    });
  };
  document.getElementById("prof-avatar-clear").onclick = () => {
    pendingAvatarData = null;
    applyAvatarEl(document.getElementById("prof-avatar-preview"), {
      ...currentUser,
      avatar_color: selectedAvatarColor,
      avatar_data: null,
    });
  };

  document.getElementById("prof-copy-username").onclick = () => {
    navigator.clipboard?.writeText(document.getElementById("prof-username").value);
    toast("Username copied", "info");
  };
  document.getElementById("prof-copy-invite").onclick = () => {
    navigator.clipboard?.writeText(document.getElementById("prof-invite").value);
    toast("Invite code copied", "info");
  };
  document.getElementById("prof-regen-invite").onclick = async () => {
    const r = await apiFetch("/api/me/invite/regenerate", { method: "POST" });
    if (r.ok) {
      const d = await r.json();
      document.getElementById("prof-invite").value = d.invite_code;
      currentUser.invite_code = d.invite_code;
      toast("Invite code regenerated", "success");
    }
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
    if (r.ok) {
      currentUser = await r.json();
      pendingAvatarData = undefined;
      applyAvatarEl(document.getElementById("rail-avatar"), currentUser);
      toast("Profile updated", "success");
    } else {
      const err = await r.json().catch(() => ({}));
      toast(err.detail || "Failed to save profile", "error");
    }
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
      body: JSON.stringify({
        old: document.getElementById("pw-old").value,
        new: document.getElementById("pw-new").value,
      }),
    });
    if (r.ok) {
      document.getElementById("pw-old").value = "";
      document.getElementById("pw-new").value = "";
      toast("Password updated; other sessions signed out", "success");
      openSettingsView("settings");
    } else {
      const err = await r.json().catch(() => ({}));
      toast(err.detail || "Password change failed", "error");
    }
  };

  document.getElementById("logout-all-btn").onclick = async () => {
    await apiFetch("/api/auth/logout-all", { method: "POST" });
    doLogout("All sessions signed out.");
  };

  document.getElementById("delete-account-form").onsubmit = async (e) => {
    e.preventDefault();
    const r = await apiFetch("/api/me", {
      method: "DELETE",
      body: JSON.stringify({
        username: document.getElementById("del-username").value.trim(),
        password: document.getElementById("del-password").value,
      }),
    });
    if (r.ok) {
      doLogout("Your account has been deleted.");
    } else {
      const err = await r.json().catch(() => ({}));
      toast(err.detail || "Delete failed", "error");
    }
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
      const resp = await fetch(apiUrl("/api/auth/me"), {
        headers: { Authorization: `Bearer ${sessionToken}` },
      });
      if (resp.ok) {
        currentUser = await resp.json();
        enterAppShell();
        return;
      }
    } catch {}
    storeToken("", true);
  }
}

boot();
