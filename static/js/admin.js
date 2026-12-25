import {
  apiUrl,
  applyPresenter,
  confirmModal,
  initPresenter,
  initTheme,
  toast,
  toggleTheme,
  wsUrl,
} from "/static/js/ui.js";

const TOKEN_KEY = "netchat_admin_token";
const ROLE_KEY = "netchat_admin_role";
const EXP_KEY = "netchat_admin_exp";

let authToken = sessionStorage.getItem(TOKEN_KEY) || "";
let authRole = sessionStorage.getItem(ROLE_KEY) || "";
let authExp = Number(sessionStorage.getItem(EXP_KEY) || 0);
let currentSection = "overview";
let adminWs = null;
let expTimer = null;
let lockoutTimer = null;

// Cached data for client-side sort/filter/settings
let usersData = [];
let usersFilter = "all";
let usersQuery = "";
let usersSort = { key: "nickname", dir: 1 };
let selectedNicks = new Set();

let messagesPage = 1;
let messagesTotal = 0;
let auditPage = 1;
let auditTotal = 0;
let auditItemsCache = [];
let reportsStatusFilter = "open";
let originalSettings = {};
let draftSettings = {};

const SETTINGS_GROUPS = [
  {
    title: "Rate Limiting & Sizes",
    items: [
      { key: "rate_limit_per_sec", label: "Rate limit (msgs/sec)", type: "number", min: 1, max: 50, help: "Sustained messages per second per client (1-50)." },
      { key: "rate_burst", label: "Rate burst", type: "number", min: 1, max: 100, help: "Burst token bucket capacity (1-100)." },
      { key: "max_message_length", label: "Max message length", type: "number", min: 50, max: 2000, help: "Maximum characters per chat message (50-2000)." },
      { key: "max_file_size_mb", label: "Max file size (MB)", type: "number", min: 1, max: 50, help: "Maximum upload size per file (1-50 MB)." },
    ],
  },
  {
    title: "Access & Security",
    items: [
      { key: "maintenance_mode", label: "Maintenance mode", type: "bool", help: "Refuses new non-admin joins with a maintenance notice." },
      { key: "global_read_only", label: "Global read-only", type: "bool", help: "Prevents non-admin users from sending chat messages." },
      { key: "require_encryption", label: "Require encryption", type: "bool", help: "Refuses plaintext chat messages from non-admins." },
    ],
  },
  {
    title: "Welcome & Heartbeat",
    items: [
      { key: "welcome_message", label: "Welcome message", type: "text", max: 200, help: "Shown to every user upon joining (max 200 chars)." },
      { key: "heartbeat_timeout", label: "Heartbeat timeout (sec)", type: "number", min: 10, max: 120, help: "Disconnect idle clients after N seconds (10-120)." },
      { key: "edit_window_minutes", label: "Edit window (minutes)", type: "number", min: 1, max: 2880, help: "Minutes after sending a message can be edited (1-2880)." },
      { key: "delete_for_everyone_window_minutes", label: "Delete for everyone window (min)", type: "number", min: 1, max: 2880, help: "Minutes after sending a user can delete for everyone (1-2880)." },
      { key: "max_group_members", label: "Max group members", type: "number", min: 2, max: 500, help: "Maximum members allowed per group (2-500)." },
    ],
  },
];

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function isPresenterOn() {
  return document.documentElement.getAttribute("data-presenter") === "true";
}

function maskIp(addr) {
  const s = String(addr || "");
  if (!isPresenterOn() || !s) return s;
  const parts = s.split(":");
  const ip = parts[0];
  const port = parts[1] ? `:${parts[1]}` : "";
  const octets = ip.split(".");
  if (octets.length === 4) {
    return `${octets[0]}.${octets[1]}.x.x${port}`;
  }
  return "xxx.xxx" + port;
}

function fmtTime(ts) {
  if (!ts) return "-";
  return new Date(ts * 1000).toLocaleString();
}

function fmtDuration(sec) {
  const s = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
}

function fmtBytes(bytes) {
  const n = Number(bytes || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

async function apiFetch(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (authToken) headers.Authorization = `Bearer ${authToken}`;
  if (options.body && typeof options.body === "string" && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }
  const resp = await fetch(apiUrl(path), { ...options, headers });
  if (resp.status === 401) {
    logout("Session expired. Please sign in again.", "warning");
    throw new Error("Unauthorized");
  }
  return resp;
}

function showEmpty(container, message) {
  container.hidden = false;
  container.replaceChildren();
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("width", "36");
  svg.setAttribute("height", "36");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.5");
  svg.style.opacity = "0.5";
  const circle = document.createElementNS("http://www.w3.org/2000/svg", "circle");
  circle.setAttribute("cx", "12");
  circle.setAttribute("cy", "12");
  circle.setAttribute("r", "9");
  svg.appendChild(circle);
  container.appendChild(svg);
  container.appendChild(el("div", "", message));
}

function scheduleAutoLogout() {
  if (expTimer) clearTimeout(expTimer);
  if (!authExp) return;
  const ms = authExp * 1000 - Date.now();
  if (ms <= 0) {
    logout("Admin session expired.", "warning");
    return;
  }
  expTimer = setTimeout(() => {
    logout("Admin session expired.", "warning");
  }, Math.min(ms, 2147483647));
}

function applyRoleVisibility() {
  const isAdmin = authRole === "admin";
  const badge = document.getElementById("admin-role-badge");
  badge.textContent = authRole.toUpperCase();
  badge.className = `badge ${isAdmin ? "badge-primary" : "badge-warning"}`;
  document.querySelectorAll("[data-admin-only='true']").forEach((node) => {
    node.hidden = !isAdmin;
  });
}

function logout(msg = "", kind = "info") {
  if (authToken) {
    fetch(apiUrl("/api/admin/logout"), {
      method: "POST",
      headers: { Authorization: `Bearer ${authToken}` },
    }).catch(() => {});
  }
  authToken = "";
  authRole = "";
  authExp = 0;
  sessionStorage.removeItem(TOKEN_KEY);
  sessionStorage.removeItem(ROLE_KEY);
  sessionStorage.removeItem(EXP_KEY);
  if (adminWs) {
    adminWs.close();
    adminWs = null;
  }
  if (expTimer) clearTimeout(expTimer);
  document.getElementById("admin-shell").hidden = true;
  document.getElementById("admin-login-view").hidden = false;
  if (msg) toast(msg, kind);
}

// --- Modal Helper for forms ---
function openFormModal({ title, desc = "", fields = [], submitText = "Confirm", danger = false }) {
  return new Promise((resolve) => {
    const backdrop = document.getElementById("action-modal");
    const titleEl = document.getElementById("action-modal-title");
    const descEl = document.getElementById("action-modal-desc");
    const form = document.getElementById("action-modal-form");

    titleEl.textContent = title;
    descEl.textContent = desc;
    form.replaceChildren();

    const inputs = {};
    for (const f of fields) {
      const lbl = el("label", "field-label", f.label);
      let inp;
      if (f.type === "select") {
        inp = el("select");
        for (const opt of f.options || []) {
          const o = el("option", "", opt.label);
          o.value = opt.value;
          inp.appendChild(o);
        }
      } else {
        inp = el("input");
        inp.type = f.type || "text";
        if (f.placeholder) inp.placeholder = f.placeholder;
        if (f.value !== undefined) inp.value = f.value;
        if (f.min !== undefined) inp.min = f.min;
        if (f.max !== undefined) inp.max = f.max;
        if (f.required) inp.required = true;
      }
      inputs[f.name] = inp;
      form.appendChild(lbl);
      form.appendChild(inp);
    }

    const row = el("div");
    row.style.cssText = "display:flex;justify-content:flex-end;gap:8px;margin-top:8px;";
    const cancelBtn = el("button", "btn", "Cancel");
    cancelBtn.type = "button";
    const okBtn = el("button", `btn ${danger ? "btn-danger" : "btn-primary"}`, submitText);
    okBtn.type = "submit";
    row.append(cancelBtn, okBtn);
    form.appendChild(row);

    const close = (val) => {
      backdrop.hidden = true;
      document.removeEventListener("keydown", onKey);
      resolve(val);
    };
    const onKey = (e) => {
      if (e.key === "Escape") close(null);
    };
    cancelBtn.onclick = () => close(null);
    backdrop.onclick = (e) => {
      if (e.target === backdrop) close(null);
    };
    form.onsubmit = (e) => {
      e.preventDefault();
      const out = {};
      for (const [k, inp] of Object.entries(inputs)) {
        out[k] = inp.value;
      }
      close(out);
    };
    document.addEventListener("keydown", onKey);
    backdrop.hidden = false;
    const firstInput = Object.values(inputs)[0] || okBtn;
    firstInput.focus();
  });
}

// --- WebSocket Live Feed ---
function connectAdminWs() {
  if (!authToken) return;
  if (adminWs) {
    try { adminWs.close(); } catch {}
  }
  const pill = document.getElementById("admin-ws-pill");
  const txt = document.getElementById("admin-ws-text");
  txt.textContent = "Connecting...";
  pill.classList.remove("online");

  adminWs = new WebSocket(wsUrl(`/ws/admin?token=${encodeURIComponent(authToken)}`));
  adminWs.onopen = () => {
    pill.classList.add("online");
    txt.textContent = "Live";
  };
  adminWs.onclose = () => {
    pill.classList.remove("online");
    txt.textContent = "Disconnected";
  };
  adminWs.onmessage = (ev) => {
    let msg;
    try { msg = JSON.parse(ev.data); } catch { return; }
    if (msg.type === "snapshot") {
      if (currentSection === "overview") loadOverview();
      return;
    }
    pushActivityEvent(msg);
    if (msg.type === "report_created") {
      refreshReportsBadge();
    }
    if (currentSection === "users" && ["user_joined", "user_left", "user_kicked", "user_banned"].includes(msg.type)) {
      loadUsers();
    }
    if (currentSection === "overview") {
      loadOverview();
    }
  };
}

function pushActivityEvent(ev) {
  const feed = document.getElementById("overview-feed");
  if (!feed) return;
  const item = el("div", "feed-item");
  const ts = new Date((ev.ts || Date.now() / 1000) * 1000).toLocaleTimeString();
  item.appendChild(el("span", "muted", ts));
  item.appendChild(el("strong", "", ev.type || "event"));
  const summaryParts = [];
  for (const [k, v] of Object.entries(ev)) {
    if (k === "type" || k === "ts") continue;
    const val = k === "addr" ? maskIp(v) : String(v);
    summaryParts.push(`${k}=${val}`);
  }
  item.appendChild(el("span", "", summaryParts.join(" ")));
  feed.prepend(item);
  while (feed.children.length > 50) feed.lastChild.remove();
}

async function refreshReportsBadge() {
  try {
    const resp = await apiFetch("/api/admin/reports?status=open");
    if (!resp.ok) return;
    const rows = await resp.json();
    const badge = document.getElementById("reports-badge");
    if (rows.length > 0) {
      badge.textContent = String(rows.length);
      badge.hidden = false;
    } else {
      badge.hidden = true;
    }
  } catch {}
}

// --- Section Switching ---
function switchSection(sec) {
  currentSection = sec;
  document.querySelectorAll(".admin-nav-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.section === sec);
  });
  document.querySelectorAll(".admin-section").forEach((panel) => {
    panel.hidden = panel.id !== `sec-${sec}`;
  });
  const activeBtn = document.querySelector(`.admin-nav-item[data-section="${sec}"]`);
  document.getElementById("section-heading").textContent = activeBtn ? activeBtn.textContent.replace(/\d+$/, "").trim() : sec;

  // Close mobile drawer
  document.getElementById("admin-sidebar").classList.remove("open");
  document.getElementById("sidebar-backdrop").classList.remove("open");

  if (sec === "overview") loadOverview();
  else if (sec === "users") loadUsers();
  else if (sec === "bans") loadBansAndMutes();
  else if (sec === "rooms") loadRooms();
  else if (sec === "messages") loadMessages();
  else if (sec === "reports") loadReports();
  else if (sec === "announcements") loadAnnouncements();
  else if (sec === "wordfilter") loadWordFilter();
  else if (sec === "files") loadFiles();
  else if (sec === "settings") loadSettings();
  else if (sec === "audit") loadAudit();
}

// --- Overview ---
function renderBarChart(container, hourly) {
  container.replaceChildren();
  const maxVal = Math.max(1, ...hourly.map((h) => h.count));
  const w = 600;
  const h = 150;
  const barW = Math.floor((w - 20) / Math.max(1, hourly.length));
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", `0 0 ${w} ${h + 24}`);
  svg.setAttribute("width", "100%");
  svg.setAttribute("height", "170");

  hourly.forEach((pt, idx) => {
    const bh = Math.round((pt.count / maxVal) * (h - 14));
    const x = 10 + idx * barW;
    const y = h - bh;
    const rect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
    rect.setAttribute("x", String(x + 2));
    rect.setAttribute("y", String(y));
    rect.setAttribute("width", String(Math.max(4, barW - 4)));
    rect.setAttribute("height", String(Math.max(2, bh)));
    rect.setAttribute("rx", "3");
    rect.setAttribute("fill", "var(--accent, #6366F1)");
    const title = document.createElementNS("http://www.w3.org/2000/svg", "title");
    title.textContent = `${pt.label} UTC: ${pt.count} messages`;
    rect.appendChild(title);
    svg.appendChild(rect);

    if (idx % 4 === 0) {
      const lbl = document.createElementNS("http://www.w3.org/2000/svg", "text");
      lbl.setAttribute("x", String(x + 2));
      lbl.setAttribute("y", String(h + 16));
      lbl.setAttribute("font-size", "10");
      lbl.setAttribute("fill", "currentColor");
      lbl.setAttribute("opacity", "0.65");
      lbl.textContent = pt.label;
      svg.appendChild(lbl);
    }
  });
  container.appendChild(svg);
}

async function loadOverview() {
  try {
    const resp = await apiFetch("/api/admin/overview");
    if (!resp.ok) return;
    const data = await resp.json();

    const kpis = document.getElementById("overview-kpis");
    kpis.replaceChildren();
    const cards = [
      { label: "Online Users", val: String(data.online_total), sub: `TCP: ${data.online_tcp} · WebSocket: ${data.online_ws}` },
      { label: "Messages (24h)", val: String(data.messages_24h), sub: `Active rooms: ${data.active_rooms}` },
      { label: "Open Reports", val: String(data.open_reports), sub: `Bans: ${data.active_bans} · Mutes: ${data.active_mutes}` },
      { label: "Rate Limit Hits", val: String(data.rate_limit_violations), sub: `Traffic: ${fmtBytes(data.total_bytes_in + data.total_bytes_out)}` },
    ];
    for (const c of cards) {
      const card = el("div", "card kpi-card");
      card.appendChild(el("div", "kpi-label", c.label));
      card.appendChild(el("div", "kpi-value", c.val));
      card.appendChild(el("div", "kpi-sub", c.sub));
      kpis.appendChild(card);
    }

    document.getElementById("overview-24h-label").textContent = `${data.messages_24h} total`;
    renderBarChart(document.getElementById("overview-chart"), data.messages_per_hour || []);

    const dbBadge = document.getElementById("overview-db-badge");
    dbBadge.textContent = `${data.deployment_mode} (${data.db_status})`;
    dbBadge.className = `badge ${data.db_status === "ok" ? "badge-success" : "badge-danger"}`;

    const sys = document.getElementById("overview-system");
    sys.replaceChildren();
    const rows = [
      ["Uptime", fmtDuration(data.uptime_sec)],
      ["Bytes In / Out", `${fmtBytes(data.total_bytes_in)} / ${fmtBytes(data.total_bytes_out)}`],
      ["Active Bans", String(data.active_bans)],
      ["Active Mutes", String(data.active_mutes)],
    ];
    for (const [k, v] of rows) {
      const r = el("div", "kv-row");
      r.append(el("span", "muted", k), el("strong", "", v));
      sys.appendChild(r);
    }

    const topRooms = document.getElementById("overview-top-rooms");
    topRooms.replaceChildren();
    if (!data.top_rooms || data.top_rooms.length === 0) {
      topRooms.appendChild(el("span", "muted", "No room activity in last 24h."));
    } else {
      for (const rm of data.top_rooms) {
        const r = el("div", "kv-row");
        r.append(el("span", "", `#${rm.room}`), el("span", "muted", `${rm.messages} msgs`));
        topRooms.appendChild(r);
      }
    }
  } catch (err) {
    toast(`Failed to load overview: ${err.message}`, "error");
  }
}

// --- Users ---
async function loadUsers() {
  try {
    const [resp, regResp] = await Promise.all([
      apiFetch("/api/admin/users"),
      apiFetch(`/api/admin/registered-users?q=${encodeURIComponent((document.getElementById("reg-users-search")?.value || "").trim())}`),
    ]);
    if (resp.ok) {
      usersData = await resp.json();
      renderUsers();
    }
    if (regResp.ok) {
      renderRegisteredUsers(await regResp.json());
    }
  } catch {}
}

function renderRegisteredUsers(rows) {
  const tbody = document.getElementById("reg-users-tbody");
  const empty = document.getElementById("reg-users-empty");
  if (!tbody) return;
  tbody.replaceChildren();
  if (!rows || rows.length === 0) {
    showEmpty(empty, "No registered accounts found.");
    return;
  }
  empty.hidden = true;
  for (const u of rows) {
    const tr = document.createElement("tr");
    const status = !u.is_active ? "Deleted" : u.is_banned ? "Banned" : u.online ? "Online" : "Offline";
    const statusCls = !u.is_active || u.is_banned ? "badge-danger" : u.online ? "badge-success" : "";
    const tdStatus = document.createElement("td");
    tdStatus.appendChild(el("span", `badge ${statusCls}`, status));

    const tdAct = document.createElement("td");
    const acts = el("div", "row-actions");
    if (authRole === "admin" && u.is_active) {
      const rstBtn = el("button", "btn btn-xs", "Reset Sessions");
      rstBtn.onclick = async () => {
        const r = await apiFetch(`/api/admin/users/${u.id}/reset-sessions`, { method: "POST" });
        if (r.ok) { toast(`Reset sessions for @${u.username}`, "info"); loadUsers(); }
      };
      const banBtn = el("button", `btn btn-xs ${u.is_banned ? "" : "btn-danger"}`, u.is_banned ? "Unban" : "Ban");
      banBtn.onclick = async () => {
        if (u.is_banned) {
          const r = await apiFetch(`/api/admin/ban/${encodeURIComponent(u.username)}`, { method: "DELETE" });
          if (r.ok) { toast(`Unbanned @${u.username}`, "success"); loadUsers(); }
        } else {
          const r = await apiFetch("/api/admin/ban", { method: "POST", body: JSON.stringify({ nickname: u.username, reason: "Banned by admin" }) });
          if (r.ok) { toast(`Banned @${u.username}`, "success"); loadUsers(); }
        }
      };
      const delBtn = el("button", "btn btn-xs btn-danger", "Delete");
      delBtn.onclick = async () => {
        const ok = await confirmModal({
          title: `Delete account @${u.username}?`,
          body: "This anonymizes the user and revokes all sessions.",
          confirmText: "Delete",
          danger: true,
        });
        if (!ok) return;
        const r = await apiFetch(`/api/admin/users/${u.id}/account`, { method: "DELETE" });
        if (r.ok) { toast(`Deleted @${u.username}`, "info"); loadUsers(); }
      };
      acts.append(rstBtn, banBtn, delBtn);
    }
    tdAct.appendChild(acts);

    tr.append(
      el("td", "", String(u.id)),
      el("td", "", `@${u.username}`),
      el("td", "", u.display_name),
      el("td", "", u.role),
      tdStatus,
      el("td", "", fmtTime(u.created_at)),
      el("td", "", fmtTime(u.last_seen_at)),
      tdAct
    );
    tbody.appendChild(tr);
  }
}

function renderUsers() {
  const tbody = document.getElementById("users-tbody");
  const empty = document.getElementById("users-empty");
  tbody.replaceChildren();

  const q = usersQuery.trim().toLowerCase();
  let list = usersData.filter((u) => {
    if (usersFilter === "tcp" && u.kind !== "tcp") return false;
    if (usersFilter === "web" && u.kind === "tcp") return false;
    if (usersFilter === "muted" && !u.muted) return false;
    if (q) {
      const hay = `${u.nickname} ${u.room} ${u.addr}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  list.sort((a, b) => {
    const av = a[usersSort.key] ?? "";
    const bv = b[usersSort.key] ?? "";
    if (typeof av === "number" && typeof bv === "number") return (av - bv) * usersSort.dir;
    return String(av).localeCompare(String(bv)) * usersSort.dir;
  });

  if (list.length === 0) {
    showEmpty(empty, "No connected users match this filter.");
    return;
  }
  empty.hidden = true;

  for (const u of list) {
    const tr = document.createElement("tr");
    const tdChk = document.createElement("td");
    const chk = document.createElement("input");
    chk.type = "checkbox";
    chk.checked = selectedNicks.has(u.nickname);
    chk.onchange = () => {
      if (chk.checked) selectedNicks.add(u.nickname);
      else selectedNicks.delete(u.nickname);
      updateBulkBar();
    };
    tdChk.appendChild(chk);

    const tdNick = el("td", "", u.nickname);
    if (u.is_admin) {
      tdNick.append(" ");
      tdNick.appendChild(el("span", "badge badge-primary", (u.admin_role || "admin").toUpperCase()));
    }

    const tdType = document.createElement("td");
    tdType.appendChild(el("span", `badge ${u.kind === "tcp" ? "badge-info" : "badge-primary"}`, u.kind === "tcp" ? "TCP" : "WebSocket"));

    const tdAddr = el("td", "", maskIp(u.addr));
    const tdRoom = el("td", "", `#${u.room}`);

    const tdLat = document.createElement("td");
    if (u.latency_ms === null || u.latency_ms === undefined) {
      tdLat.textContent = "-";
    } else {
      const cls = u.latency_ms < 50 ? "lat-good" : u.latency_ms < 150 ? "lat-warn" : "lat-bad";
      tdLat.appendChild(el("span", cls, `${u.latency_ms} ms`));
    }

    const tdStatus = document.createElement("td");
    tdStatus.appendChild(el("span", `badge ${u.muted ? "badge-warning" : "badge-success"}`, u.muted ? "Muted" : "Active"));

    const tdAct = document.createElement("td");
    const acts = el("div", "row-actions");

    const msgBtn = el("button", "btn btn-xs", "Msg");
    msgBtn.onclick = async () => {
      const res = await openFormModal({
        title: `Message ${u.nickname}`,
        fields: [{ name: "text", label: "Private message from Admin", required: true }],
      });
      if (!res) return;
      const r = await apiFetch(`/api/admin/users/${encodeURIComponent(u.nickname)}/message`, {
        method: "POST",
        body: JSON.stringify({ text: res.text }),
      });
      if (r.ok) toast(`Message sent to ${u.nickname}`, "success");
    };

    const warnBtn = el("button", "btn btn-xs", "Warn");
    warnBtn.onclick = async () => {
      const res = await openFormModal({
        title: `Warn ${u.nickname}`,
        fields: [{ name: "text", label: "Warning message", required: true }],
      });
      if (!res) return;
      const r = await apiFetch(`/api/admin/users/${encodeURIComponent(u.nickname)}/warn`, {
        method: "POST",
        body: JSON.stringify({ text: res.text }),
      });
      if (r.ok) toast(`Warned ${u.nickname}`, "success");
    };

    const muteBtn = el("button", "btn btn-xs", u.muted ? "Unmute" : "Mute");
    muteBtn.onclick = async () => {
      if (u.muted) {
        const r = await apiFetch(`/api/admin/users/${encodeURIComponent(u.nickname)}/unmute`, { method: "POST" });
        if (r.ok) { toast(`Unmuted ${u.nickname}`, "success"); loadUsers(); }
      } else {
        const res = await openFormModal({
          title: `Mute ${u.nickname}`,
          fields: [
            { name: "minutes", label: "Duration (minutes)", type: "number", value: "10", min: "1", max: "525600", required: true },
            { name: "reason", label: "Reason", placeholder: "Optional reason" },
          ],
        });
        if (!res) return;
        const r = await apiFetch(`/api/admin/users/${encodeURIComponent(u.nickname)}/mute`, {
          method: "POST",
          body: JSON.stringify({ minutes: Number(res.minutes), reason: res.reason }),
        });
        if (r.ok) { toast(`Muted ${u.nickname}`, "success"); loadUsers(); }
      }
    };

    const kickBtn = el("button", "btn btn-xs btn-danger", "Kick");
    kickBtn.onclick = async () => {
      const ok = await confirmModal({
        title: `Kick ${u.nickname}?`,
        body: `${u.nickname} will be disconnected immediately.`,
        confirmText: "Kick",
        danger: true,
      });
      if (!ok) return;
      const r = await apiFetch(`/api/admin/users/${encodeURIComponent(u.nickname)}/kick`, {
        method: "POST",
        body: JSON.stringify({ reason: "Kicked by moderator" }),
      });
      if (r.ok) { toast(`Kicked ${u.nickname}`, "success"); loadUsers(); }
    };

    acts.append(msgBtn, warnBtn, muteBtn, kickBtn);

    if (authRole === "admin") {
      const banBtn = el("button", "btn btn-xs btn-danger", "Ban");
      banBtn.onclick = async () => {
        const res = await openFormModal({
          title: `Ban ${u.nickname}`,
          danger: true,
          submitText: "Ban User",
          fields: [
            { name: "reason", label: "Reason", placeholder: "Violation of rules" },
            { name: "minutes", label: "Duration in minutes (empty = permanent)", type: "number", min: "1", max: "525600" },
          ],
        });
        if (!res) return;
        const mins = res.minutes.trim() ? Number(res.minutes) : null;
        const r = await apiFetch("/api/admin/ban", {
          method: "POST",
          body: JSON.stringify({ nickname: u.nickname, reason: res.reason, minutes: mins }),
        });
        if (r.ok) { toast(`Banned ${u.nickname}`, "success"); loadUsers(); }
      };
      acts.appendChild(banBtn);
    }

    tdAct.appendChild(acts);
    tr.append(tdChk, tdNick, tdType, tdAddr, tdRoom, tdLat, tdStatus, tdAct);
    tbody.appendChild(tr);
  }
  updateBulkBar();
}

function updateBulkBar() {
  const bar = document.getElementById("users-bulk-bar");
  const cnt = document.getElementById("users-selected-count");
  bar.hidden = selectedNicks.size === 0;
  cnt.textContent = `${selectedNicks.size} selected`;
}

// --- Bans & Mutes ---
async function loadBansAndMutes() {
  try {
    const [bResp, mResp] = await Promise.all([
      apiFetch("/api/admin/bans"),
      apiFetch("/api/admin/mutes"),
    ]);
    if (bResp.ok) {
      const bans = await bResp.json();
      const tbody = document.getElementById("bans-tbody");
      const empty = document.getElementById("bans-empty");
      tbody.replaceChildren();
      if (bans.length === 0) showEmpty(empty, "No active bans.");
      else {
        empty.hidden = true;
        for (const b of bans) {
          const tr = document.createElement("tr");
          const expTxt = b.expires_at ? fmtTime(b.expires_at) : "Permanent";
          const tdAct = document.createElement("td");
          if (authRole === "admin") {
            const btn = el("button", "btn btn-xs", "Unban");
            btn.onclick = async () => {
              const r = await apiFetch(`/api/admin/ban/${encodeURIComponent(b.nickname)}`, { method: "DELETE" });
              if (r.ok) { toast(`Unbanned ${b.nickname}`, "success"); loadBansAndMutes(); }
            };
            tdAct.appendChild(btn);
          }
          tr.append(
            el("td", "", b.nickname),
            el("td", "", b.reason || "-"),
            el("td", "", `${b.banned_by} (${b.banned_by_role || "admin"})`),
            el("td", "", fmtTime(b.banned_at)),
            el("td", "", expTxt),
            tdAct
          );
          tbody.appendChild(tr);
        }
      }
    }
    if (mResp.ok) {
      const mutes = await mResp.json();
      const tbody = document.getElementById("mutes-tbody");
      const empty = document.getElementById("mutes-empty");
      tbody.replaceChildren();
      if (mutes.length === 0) showEmpty(empty, "No active mutes.");
      else {
        empty.hidden = true;
        const now = Math.floor(Date.now() / 1000);
        for (const m of mutes) {
          const tr = document.createElement("tr");
          const rem = Math.max(0, m.until_ts - now);
          const tdAct = document.createElement("td");
          const btn = el("button", "btn btn-xs", "Unmute");
          btn.onclick = async () => {
            const r = await apiFetch(`/api/admin/users/${encodeURIComponent(m.nickname)}/unmute`, { method: "POST" });
            if (r.ok) { toast(`Unmuted ${m.nickname}`, "success"); loadBansAndMutes(); }
          };
          tdAct.appendChild(btn);
          tr.append(
            el("td", "", m.nickname),
            el("td", "", m.reason || "-"),
            el("td", "", m.muted_by),
            el("td", "", fmtDuration(rem)),
            tdAct
          );
          tbody.appendChild(tr);
        }
      }
    }
  } catch {}
}

// --- Rooms ---
async function loadRooms() {
  const resp = await apiFetch("/api/admin/rooms");
  if (!resp.ok) return;
  const rooms = await resp.json();
  const tbody = document.getElementById("rooms-tbody");
  tbody.replaceChildren();

  for (const rm of rooms) {
    const tr = document.createElement("tr");
    const isGeneral = rm.name === "general";

    const topicInp = el("input");
    topicInp.value = rm.topic || "";
    topicInp.placeholder = "Room topic";
    topicInp.style.minWidth = "140px";
    topicInp.onchange = async () => {
      const r = await apiFetch(`/api/admin/rooms/${encodeURIComponent(rm.name)}`, {
        method: "PATCH",
        body: JSON.stringify({ topic: topicInp.value }),
      });
      if (r.ok) toast(`Updated topic for #${rm.name}`, "success");
    };

    const lockChk = el("input");
    lockChk.type = "checkbox";
    lockChk.checked = !!rm.locked;
    lockChk.disabled = isGeneral;
    lockChk.onchange = async () => {
      const r = await apiFetch(`/api/admin/rooms/${encodeURIComponent(rm.name)}`, {
        method: "PATCH",
        body: JSON.stringify({ locked: lockChk.checked }),
      });
      if (r.ok) toast(`#${rm.name} locked=${lockChk.checked}`, "success");
    };

    const roChk = el("input");
    roChk.type = "checkbox";
    roChk.checked = !!rm.read_only;
    roChk.onchange = async () => {
      const r = await apiFetch(`/api/admin/rooms/${encodeURIComponent(rm.name)}`, {
        method: "PATCH",
        body: JSON.stringify({ read_only: roChk.checked }),
      });
      if (r.ok) toast(`#${rm.name} read_only=${roChk.checked}`, "success");
    };

    const maxInp = el("input");
    maxInp.type = "number";
    maxInp.min = "0";
    maxInp.max = "500";
    maxInp.value = String(rm.max_users || 0);
    maxInp.style.width = "76px";
    maxInp.onchange = async () => {
      const r = await apiFetch(`/api/admin/rooms/${encodeURIComponent(rm.name)}`, {
        method: "PATCH",
        body: JSON.stringify({ max_users: Number(maxInp.value || 0) }),
      });
      if (r.ok) toast(`Updated max_users for #${rm.name}`, "success");
    };

    const tdTopic = document.createElement("td"); tdTopic.appendChild(topicInp);
    const tdLock = document.createElement("td"); tdLock.appendChild(lockChk);
    const tdRo = document.createElement("td"); tdRo.appendChild(roChk);
    const tdMax = document.createElement("td"); tdMax.appendChild(maxInp);

    const tdAct = document.createElement("td");
    const acts = el("div", "row-actions");
    const clearBtn = el("button", "btn btn-xs", "Clear");
    clearBtn.onclick = async () => {
      const res = await openFormModal({
        title: `Clear #${rm.name} history?`,
        desc: `Type "${rm.name}" to permanently delete stored messages in #${rm.name}.`,
        danger: true,
        submitText: "Clear History",
        fields: [{ name: "confirm", label: "Room name", required: true }],
      });
      if (!res) return;
      const r = await apiFetch(`/api/admin/rooms/${encodeURIComponent(rm.name)}/clear`, {
        method: "POST",
        body: JSON.stringify({ confirm: res.confirm }),
      });
      if (r.ok) { toast(`Cleared #${rm.name}`, "success"); loadRooms(); }
      else { const e = await r.json().catch(() => ({})); toast(e.detail || "Failed", "error"); }
    };
    acts.appendChild(clearBtn);

    if (!isGeneral) {
      const delBtn = el("button", "btn btn-xs btn-danger", "Delete");
      delBtn.onclick = async () => {
        const res = await openFormModal({
          title: `Delete #${rm.name}?`,
          desc: `Members will be moved to #general. Type "${rm.name}" to confirm.`,
          danger: true,
          submitText: "Delete Room",
          fields: [{ name: "confirm", label: "Room name", required: true }],
        });
        if (!res || res.confirm.trim() !== rm.name) {
          if (res) toast("Room name did not match.", "error");
          return;
        }
        const r = await apiFetch(`/api/admin/rooms/${encodeURIComponent(rm.name)}`, { method: "DELETE" });
        if (r.ok) { toast(`Deleted #${rm.name}`, "success"); loadRooms(); }
      };
      acts.appendChild(delBtn);
    }
    tdAct.appendChild(acts);

    tr.append(
      el("td", "", `#${rm.name}`),
      tdTopic,
      el("td", "", String(rm.members)),
      el("td", "", String(rm.message_count)),
      tdLock,
      tdRo,
      tdMax,
      tdAct
    );
    tbody.appendChild(tr);
  }
}

// --- Messages ---
async function loadMessages() {
  const params = new URLSearchParams({ page: String(messagesPage), page_size: "25" });
  const room = document.getElementById("msg-filter-room").value.trim();
  const sender = document.getElementById("msg-filter-sender").value.trim();
  const q = document.getElementById("msg-filter-q").value.trim();
  const fromD = document.getElementById("msg-filter-from").value;
  const toD = document.getElementById("msg-filter-to").value;
  if (room) params.set("room", room);
  if (sender) params.set("sender", sender);
  if (q) params.set("q", q);
  if (fromD) params.set("from_ts", String(Math.floor(new Date(fromD).getTime() / 1000)));
  if (toD) params.set("to_ts", String(Math.floor(new Date(toD).getTime() / 1000) + 86399));

  const resp = await apiFetch(`/api/admin/messages?${params.toString()}`);
  if (!resp.ok) return;
  const data = await resp.json();
  messagesTotal = data.total;
  const tbody = document.getElementById("messages-tbody");
  const empty = document.getElementById("messages-empty");
  tbody.replaceChildren();

  if (data.items.length === 0) {
    showEmpty(empty, "No messages match these filters.");
  } else {
    empty.hidden = true;
    for (const m of data.items) {
      const tr = document.createElement("tr");
      const tdText = el("td");
      if (m.deleted) {
        tdText.appendChild(el("span", "msg-deleted-text", m.text));
        tdText.appendChild(el("div", "muted", `deleted by ${m.deleted_by || "mod"}`));
      } else {
        tdText.textContent = m.text;
      }
      const tdAct = document.createElement("td");
      if (!m.deleted) {
        const delBtn = el("button", "btn btn-xs btn-danger", "Delete");
        delBtn.onclick = async () => {
          const ok = await confirmModal({
            title: "Delete message?",
            body: "This soft-deletes the message and removes it from connected clients.",
            confirmText: "Delete",
            danger: true,
          });
          if (!ok) return;
          const r = await apiFetch(`/api/admin/messages/${m.id}`, { method: "DELETE" });
          if (r.ok) { toast("Message deleted", "success"); loadMessages(); }
        };
        tdAct.appendChild(delBtn);
      }
      tr.append(
        el("td", "", String(m.id)),
        el("td", "", fmtTime(m.ts)),
        el("td", "", `#${m.room}`),
        el("td", "", m.sender),
        tdText,
        tdAct
      );
      tbody.appendChild(tr);
    }
  }
  const maxPage = Math.max(1, Math.ceil(messagesTotal / 25));
  document.getElementById("msg-page-info").textContent = `Page ${messagesPage} of ${maxPage} (${messagesTotal} total)`;
  document.getElementById("msg-prev-btn").disabled = messagesPage <= 1;
  document.getElementById("msg-next-btn").disabled = messagesPage >= maxPage;
}

// --- Reports ---
async function loadReports() {
  const qs = reportsStatusFilter ? `?status=${encodeURIComponent(reportsStatusFilter)}` : "";
  const resp = await apiFetch(`/api/admin/reports${qs}`);
  if (!resp.ok) return;
  const rows = await resp.json();
  const list = document.getElementById("reports-list");
  const empty = document.getElementById("reports-empty");
  list.replaceChildren();

  if (rows.length === 0) {
    showEmpty(empty, "No reports in this queue.");
    return;
  }
  empty.hidden = true;
  for (const r of rows) {
    const card = el("div", "card");
    const hdr = el("div", "card-header-row");
    hdr.append(
      el("strong", "", `#${r.id} · ${r.reported_nick} (${r.reason})`),
      el("span", `badge ${r.status === "open" ? "badge-danger" : "badge-success"}`, r.status.toUpperCase())
    );
    if (r.is_e2ee) {
      hdr.appendChild(el("span", "badge badge-primary", "🔒 E2EE"));
    }
    const snap = el("p", "", r.message_text_snapshot);
    snap.style.cssText = "margin:6px 0;padding:8px;border-radius:8px;background:var(--surface-2);";
    if (r.is_e2ee) {
      const eNote = el("div", "muted", "🔒 Encrypted message — message content is only available because the reporter shared it.");
      eNote.style.cssText = "font-size:11px;margin-bottom:4px;";
      card.append(hdr, eNote, snap);
    } else {
      card.append(hdr, snap);
    }
    const meta = el("div", "muted", `Reported by ${r.reporter} at ${fmtTime(r.ts)}`);
    meta.style.fontSize = "var(--fs-xs)";
    card.append(meta);

    if (r.status === "open") {
      const acts = el("div", "row-actions");
      acts.style.marginTop = "10px";
      const dismissBtn = el("button", "btn btn-xs", "Dismiss");
      dismissBtn.onclick = async () => {
        const res = await apiFetch(`/api/admin/reports/${r.id}/dismiss`, { method: "POST" });
        if (res.ok) { toast("Report dismissed", "info"); loadReports(); refreshReportsBadge(); }
      };
      const resolveBtn = el("button", "btn btn-xs btn-primary", "Resolve");
      resolveBtn.onclick = async () => {
        const res = await apiFetch(`/api/admin/reports/${r.id}/resolve`, {
          method: "POST",
          body: JSON.stringify({ action: "none" }),
        });
        if (res.ok) { toast("Report resolved", "success"); loadReports(); refreshReportsBadge(); }
      };
      const delMuteBtn = el("button", "btn btn-xs btn-danger", "Delete & Mute 10m");
      delMuteBtn.onclick = async () => {
        const res = await apiFetch(`/api/admin/reports/${r.id}/resolve`, {
          method: "POST",
          body: JSON.stringify({ action: "delete_and_mute" }),
        });
        if (res.ok) { toast("Message deleted & user muted 10m", "success"); loadReports(); refreshReportsBadge(); }
      };
      acts.append(dismissBtn, resolveBtn, delMuteBtn);
      card.appendChild(acts);
    }
    list.appendChild(card);
  }

  // Read-only Safety & User Reports (/api/admin/user-reports)
  try {
    const uResp = await apiFetch(`/api/admin/user-reports${qs}`);
    if (uResp.ok) {
      const uRows = await uResp.json();
      if (uRows.length > 0) {
        empty.hidden = true;
        const secTitle = el("h3", "section-title", "Safety & User Reports (Read-Only)");
        secTitle.style.marginTop = "16px";
        list.appendChild(secTitle);
        for (const ur of uRows) {
          const card = el("div", "card");
          const hdr = el("div", "card-header-row");
          hdr.append(
            el("strong", "", `Safety #${ur.id} · ${ur.target_username ? "@" + ur.target_username : "conv:" + ur.conversation_id} (${ur.reason})`),
            el("span", "badge badge-primary", String(ur.status || "open").toUpperCase())
          );
          card.appendChild(hdr);
          if (ur.details) {
            const det = el("p", "", ur.details);
            det.style.cssText = "margin:6px 0;padding:8px;border-radius:8px;background:var(--surface-2);";
            card.appendChild(det);
          }
          const meta = el("div", "muted", `By @${ur.reporter_username || ur.reporter_id} · ${fmtTime(ur.created_at)}`);
          meta.style.fontSize = "var(--fs-xs)";
          card.appendChild(meta);
          list.appendChild(card);
        }
      }
    }
  } catch {}
}

// --- Announcements ---
async function loadAnnouncements() {
  const resp = await apiFetch("/api/admin/announcements");
  if (!resp.ok) return;
  const rows = await resp.json();
  const list = document.getElementById("announcements-list");
  const empty = document.getElementById("announcements-empty");
  list.replaceChildren();
  if (rows.length === 0) {
    showEmpty(empty, "No announcements yet.");
    return;
  }
  empty.hidden = true;
  for (const a of rows) {
    const card = el("div", "card");
    const hdr = el("div", "card-header-row");
    hdr.append(
      el("strong", "", `Room: ${a.room} · ${a.pinned ? "Pinned" : "One-time"}`),
      el("span", "muted", fmtTime(a.ts))
    );
    card.append(hdr, el("p", "", a.text));
    if (authRole === "admin") {
      const delBtn = el("button", "btn btn-xs btn-danger", "Remove");
      delBtn.onclick = async () => {
        const r = await apiFetch(`/api/admin/announcements/${a.id}`, { method: "DELETE" });
        if (r.ok) { toast("Announcement removed", "success"); loadAnnouncements(); }
      };
      card.appendChild(delBtn);
    }
    list.appendChild(card);
  }
}

// --- Word Filter ---
async function loadWordFilter() {
  const resp = await apiFetch("/api/admin/wordfilter");
  if (!resp.ok) return;
  const rows = await resp.json();
  const tbody = document.getElementById("wordfilter-tbody");
  const empty = document.getElementById("wordfilter-empty");
  tbody.replaceChildren();
  if (rows.length === 0) {
    showEmpty(empty, "No filtered words configured.");
    return;
  }
  empty.hidden = true;
  for (const w of rows) {
    const tr = document.createElement("tr");
    const tdAct = document.createElement("td");
    const btn = el("button", "btn btn-xs btn-danger", "Delete");
    btn.onclick = async () => {
      const r = await apiFetch(`/api/admin/wordfilter/${encodeURIComponent(w.word)}`, { method: "DELETE" });
      if (r.ok) { toast(`Removed '${w.word}'`, "success"); loadWordFilter(); }
    };
    tdAct.appendChild(btn);
    tr.append(
      el("td", "", w.word),
      el("td", "", w.action),
      el("td", "", w.added_by),
      tdAct
    );
    tbody.appendChild(tr);
  }
}

// --- Files ---
async function loadFiles() {
  const resp = await apiFetch("/api/admin/files");
  if (!resp.ok) return;
  const data = await resp.json();
  document.getElementById("files-total-size").textContent = fmtBytes(data.total_bytes);
  const tbody = document.getElementById("files-tbody");
  const empty = document.getElementById("files-empty");
  tbody.replaceChildren();
  if (!data.files || data.files.length === 0) {
    showEmpty(empty, "No uploaded files stored.");
    return;
  }
  empty.hidden = true;
  for (const f of data.files) {
    const tr = document.createElement("tr");
    const tdAct = document.createElement("td");
    const acts = el("div", "row-actions");
    const dl = el("a", "btn btn-xs", "Download");
    dl.href = apiUrl(`/files/${encodeURIComponent(f.id)}`);
    dl.target = "_blank";
    acts.appendChild(dl);
    if (authRole === "admin") {
      const del = el("button", "btn btn-xs btn-danger", "Delete");
      del.onclick = async () => {
        const ok = await confirmModal({
          title: `Delete ${f.name}?`,
          body: "This removes the file from disk.",
          confirmText: "Delete",
          danger: true,
        });
        if (!ok) return;
        const r = await apiFetch(`/api/admin/files/${encodeURIComponent(f.id)}`, { method: "DELETE" });
        if (r.ok) { toast("File deleted", "success"); loadFiles(); }
      };
      acts.appendChild(del);
    }
    tdAct.appendChild(acts);
    tr.append(
      el("td", "", f.name),
      el("td", "", fmtBytes(f.size)),
      el("td", "", f.uploader || "-"),
      el("td", "", `#${f.room || "general"}`),
      el("td", "", fmtTime(f.ts)),
      tdAct
    );
    tbody.appendChild(tr);
  }
}

// --- Settings ---
async function loadSettings() {
  const resp = await apiFetch("/api/admin/settings");
  if (!resp.ok) return;
  originalSettings = await resp.json();
  draftSettings = { ...originalSettings };
  renderSettings();
}

function updateSaveBar() {
  const changed = Object.keys(originalSettings).some((k) => originalSettings[k] !== draftSettings[k]);
  document.getElementById("settings-save-bar").hidden = !changed;
}

function renderSettings() {
  const grid = document.getElementById("settings-grid");
  grid.replaceChildren();
  for (const grp of SETTINGS_GROUPS) {
    const card = el("div", "card");
    card.appendChild(el("h2", "section-title", grp.title));
    for (const item of grp.items) {
      const wrap = el("div", "setting-item");
      const lbl = el("label", "field-label", item.label);
      let input;
      if (item.type === "bool") {
        input = el("input");
        input.type = "checkbox";
        input.checked = !!draftSettings[item.key];
        input.onchange = () => {
          draftSettings[item.key] = input.checked;
          updateSaveBar();
        };
        const row = el("label", "checkbox-inline");
        row.append(input, el("span", "", item.label));
        wrap.appendChild(row);
      } else {
        input = el("input");
        input.type = item.type === "number" ? "number" : "text";
        if (item.min !== undefined) input.min = item.min;
        if (item.max !== undefined) input.max = item.max;
        input.value = String(draftSettings[item.key] ?? "");
        input.oninput = () => {
          draftSettings[item.key] = item.type === "number" ? Number(input.value) : input.value;
          updateSaveBar();
        };
        wrap.append(lbl, input);
      }
      wrap.appendChild(el("span", "setting-helper", item.help));
      card.appendChild(wrap);
    }
    grid.appendChild(card);
  }
  updateSaveBar();
}

// --- Audit Log ---
async function loadAudit() {
  const params = new URLSearchParams({ page: String(auditPage), page_size: "30" });
  const actor = document.getElementById("audit-filter-actor").value.trim();
  const action = document.getElementById("audit-filter-action").value.trim();
  const fromD = document.getElementById("audit-filter-from").value;
  const toD = document.getElementById("audit-filter-to").value;
  if (actor) params.set("actor", actor);
  if (action) params.set("action", action);
  if (fromD) params.set("from_ts", String(Math.floor(new Date(fromD).getTime() / 1000)));
  if (toD) params.set("to_ts", String(Math.floor(new Date(toD).getTime() / 1000) + 86399));

  const resp = await apiFetch(`/api/admin/audit?${params.toString()}`);
  if (!resp.ok) return;
  const data = await resp.json();
  auditTotal = data.total;
  auditItemsCache = data.items || [];
  const tbody = document.getElementById("audit-tbody");
  const empty = document.getElementById("audit-empty");
  tbody.replaceChildren();

  if (auditItemsCache.length === 0) {
    showEmpty(empty, "No audit records match these filters.");
  } else {
    empty.hidden = true;
    for (const a of auditItemsCache) {
      const tr = document.createElement("tr");
      const tdDet = document.createElement("td");
      const expBtn = el("button", "btn btn-xs", "Details");
      const detailRow = el("tr", "audit-detail-row");
      detailRow.hidden = true;
      const detailTd = document.createElement("td");
      detailTd.colSpan = 7;
      detailTd.textContent = a.detail || "(no extra detail)";
      detailRow.appendChild(detailTd);
      expBtn.onclick = () => { detailRow.hidden = !detailRow.hidden; };
      tdDet.appendChild(expBtn);

      tr.append(
        el("td", "", String(a.id)),
        el("td", "", fmtTime(a.ts)),
        el("td", "", a.actor_label),
        el("td", "", a.action),
        el("td", "", a.target || "-"),
        el("td", "", maskIp(a.ip || "-")),
        tdDet
      );
      tbody.append(tr, detailRow);
    }
  }
  const maxPage = Math.max(1, Math.ceil(auditTotal / 30));
  document.getElementById("audit-page-info").textContent = `Page ${auditPage} of ${maxPage} (${auditTotal} total)`;
  document.getElementById("audit-prev-btn").disabled = auditPage <= 1;
  document.getElementById("audit-next-btn").disabled = auditPage >= maxPage;
}

// --- Init & Event Bindings ---
async function initApp() {
  initTheme();
  initPresenter();

  document.getElementById("login-theme-toggle").onclick = toggleTheme;
  document.getElementById("theme-toggle").onclick = toggleTheme;
  document.getElementById("presenter-toggle").onclick = () => {
    applyPresenter(!isPresenterOn());
    if (currentSection === "users") renderUsers();
    if (currentSection === "audit") loadAudit();
  };
  document.getElementById("tools-presenter-btn").onclick = () => {
    applyPresenter(!isPresenterOn());
  };

  const pwInp = document.getElementById("admin-password-input");
  const togglePw = document.getElementById("toggle-pw-btn");
  togglePw.onclick = () => {
    const show = pwInp.type === "password";
    pwInp.type = show ? "text" : "password";
    togglePw.textContent = show ? "Hide" : "Show";
  };

  document.getElementById("admin-login-form").onsubmit = async (e) => {
    e.preventDefault();
    const btn = document.getElementById("admin-login-btn");
    const errEl = document.getElementById("admin-login-error");
    errEl.hidden = true;
    btn.disabled = true;
    btn.textContent = "Signing in...";
    try {
      const resp = await fetch(apiUrl("/api/admin/login"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: pwInp.value }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        if (resp.status === 429 && data.retry_after) {
          let rem = Number(data.retry_after);
          if (lockoutTimer) clearInterval(lockoutTimer);
          const updateLock = () => {
            errEl.textContent = `Too many failed attempts. Try again in ${rem}s.`;
            errEl.hidden = false;
            if (rem <= 0) clearInterval(lockoutTimer);
            rem -= 1;
          };
          updateLock();
          lockoutTimer = setInterval(updateLock, 1000);
        } else {
          errEl.textContent = data.detail || "Invalid password.";
          errEl.hidden = false;
        }
        return;
      }
      authToken = data.token;
      authRole = data.role;
      authExp = Number(data.expires_at || 0);
      sessionStorage.setItem(TOKEN_KEY, authToken);
      sessionStorage.setItem(ROLE_KEY, authRole);
      sessionStorage.setItem(EXP_KEY, String(authExp));
      pwInp.value = "";
      enterShell();
    } finally {
      btn.disabled = false;
      btn.textContent = "Sign In";
    }
  };

  document.getElementById("admin-logout-btn").onclick = () => logout("Signed out.");

  document.getElementById("mobile-menu-btn").onclick = () => {
    document.getElementById("admin-sidebar").classList.toggle("open");
    document.getElementById("sidebar-backdrop").classList.toggle("open");
  };
  document.getElementById("sidebar-backdrop").onclick = () => {
    document.getElementById("admin-sidebar").classList.remove("open");
    document.getElementById("sidebar-backdrop").classList.remove("open");
  };

  document.getElementById("admin-nav").addEventListener("click", (e) => {
    const btn = e.target.closest(".admin-nav-item");
    if (btn && btn.dataset.section) switchSection(btn.dataset.section);
  });

  // Users search (300ms debounce) & filters & sort & bulk
  let searchTimer = null;
  document.getElementById("users-search").oninput = (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      usersQuery = e.target.value;
      renderUsers();
    }, 300);
  };
  let regTimer = null;
  document.getElementById("reg-users-search").oninput = () => {
    clearTimeout(regTimer);
    regTimer = setTimeout(() => loadUsers(), 300);
  };
  document.getElementById("users-filter-chips").addEventListener("click", (e) => {
    const chip = e.target.closest(".chip");
    if (!chip) return;
    document.querySelectorAll("#users-filter-chips .chip").forEach((c) => c.classList.remove("active"));
    chip.classList.add("active");
    usersFilter = chip.dataset.filter;
    renderUsers();
  });
  document.querySelectorAll("#sec-users th.sortable").forEach((th) => {
    th.onclick = () => {
      const k = th.dataset.sort;
      if (usersSort.key === k) usersSort.dir *= -1;
      else { usersSort.key = k; usersSort.dir = 1; }
      renderUsers();
    };
  });
  document.getElementById("users-select-all").onchange = (e) => {
    if (e.target.checked) usersData.forEach((u) => selectedNicks.add(u.nickname));
    else selectedNicks.clear();
    renderUsers();
  };
  document.getElementById("bulk-kick-btn").onclick = async () => {
    const nicks = Array.from(selectedNicks);
    const ok = await confirmModal({
      title: `Kick ${nicks.length} users?`,
      body: nicks.join(", "),
      confirmText: "Kick All",
      danger: true,
    });
    if (!ok) return;
    for (const n of nicks) {
      await apiFetch(`/api/admin/users/${encodeURIComponent(n)}/kick`, {
        method: "POST",
        body: JSON.stringify({ reason: "Bulk kick" }),
      });
    }
    selectedNicks.clear();
    toast(`Kicked ${nicks.length} users`, "success");
    loadUsers();
  };
  document.getElementById("bulk-mute-btn").onclick = async () => {
    const nicks = Array.from(selectedNicks);
    const res = await openFormModal({
      title: `Mute ${nicks.length} users`,
      fields: [
        { name: "minutes", label: "Duration (minutes)", type: "number", value: "10", min: "1", max: "525600", required: true },
        { name: "reason", label: "Reason", value: "Bulk mute" },
      ],
    });
    if (!res) return;
    for (const n of nicks) {
      await apiFetch(`/api/admin/users/${encodeURIComponent(n)}/mute`, {
        method: "POST",
        body: JSON.stringify({ minutes: Number(res.minutes), reason: res.reason }),
      });
    }
    selectedNicks.clear();
    toast(`Muted ${nicks.length} users`, "success");
    loadUsers();
  };

  // Bans tabs + manual ban modal
  document.getElementById("bans-tabs").addEventListener("click", (e) => {
    const chip = e.target.closest(".chip");
    if (!chip) return;
    document.querySelectorAll("#bans-tabs .chip").forEach((c) => c.classList.remove("active"));
    chip.classList.add("active");
    const isBans = chip.dataset.tab === "bans";
    document.getElementById("bans-panel").hidden = !isBans;
    document.getElementById("mutes-panel").hidden = isBans;
  });
  document.getElementById("open-ban-modal-btn").onclick = async () => {
    const res = await openFormModal({
      title: "Ban User",
      danger: true,
      submitText: "Ban",
      fields: [
        { name: "nickname", label: "Nickname", required: true },
        { name: "reason", label: "Reason" },
        { name: "minutes", label: "Minutes (empty = permanent)", type: "number", min: "1", max: "525600" },
      ],
    });
    if (!res) return;
    const mins = res.minutes.trim() ? Number(res.minutes) : null;
    const r = await apiFetch("/api/admin/ban", {
      method: "POST",
      body: JSON.stringify({ nickname: res.nickname.trim(), reason: res.reason, minutes: mins }),
    });
    if (r.ok) { toast(`Banned ${res.nickname}`, "success"); loadBansAndMutes(); }
    else { const err = await r.json().catch(() => ({})); toast(err.detail || "Ban failed", "error"); }
  };

  // Create room
  document.getElementById("open-create-room-btn").onclick = async () => {
    const res = await openFormModal({
      title: "Create Room",
      fields: [
        { name: "name", label: "Room name (1-20 chars, no spaces)", required: true },
        { name: "topic", label: "Topic" },
        { name: "max_users", label: "Max users (0 = unlimited)", type: "number", value: "0", min: "0", max: "500" },
      ],
    });
    if (!res) return;
    const r = await apiFetch("/api/admin/rooms", {
      method: "POST",
      body: JSON.stringify({ name: res.name.trim(), topic: res.topic, max_users: Number(res.max_users || 0) }),
    });
    if (r.ok) { toast(`Created #${res.name}`, "success"); loadRooms(); }
    else { const err = await r.json().catch(() => ({})); toast(err.detail || "Failed", "error"); }
  };

  // Messages filter & pagination & CSV export
  document.getElementById("msg-search-btn").onclick = () => { messagesPage = 1; loadMessages(); };
  document.getElementById("msg-prev-btn").onclick = () => { if (messagesPage > 1) { messagesPage -= 1; loadMessages(); } };
  document.getElementById("msg-next-btn").onclick = () => { messagesPage += 1; loadMessages(); };
  document.getElementById("msg-export-btn").onclick = async () => {
    const resp = await apiFetch("/api/admin/messages/export.csv");
    if (!resp.ok) return;
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "netchat-messages.csv";
    a.click();
    URL.revokeObjectURL(url);
  };

  // Reports tabs
  document.getElementById("reports-tabs").addEventListener("click", (e) => {
    const chip = e.target.closest(".chip");
    if (!chip) return;
    document.querySelectorAll("#reports-tabs .chip").forEach((c) => c.classList.remove("active"));
    chip.classList.add("active");
    reportsStatusFilter = chip.dataset.status;
    loadReports();
  });

  // Announcements form
  document.getElementById("announce-form").onsubmit = async (e) => {
    e.preventDefault();
    const text = document.getElementById("announce-text").value.trim();
    const room = document.getElementById("announce-room").value.trim() || "all";
    const pinned = document.getElementById("announce-pinned").checked;
    const r = await apiFetch("/api/admin/announce", {
      method: "POST",
      body: JSON.stringify({ text, room, pinned }),
    });
    if (r.ok) {
      document.getElementById("announce-text").value = "";
      toast("Announcement sent", "success");
      loadAnnouncements();
    } else {
      const err = await r.json().catch(() => ({}));
      toast(err.detail || "Failed", "error");
    }
  };

  // Word Filter form
  document.getElementById("wordfilter-form").onsubmit = async (e) => {
    e.preventDefault();
    const word = document.getElementById("wf-word").value.trim();
    const action = document.getElementById("wf-action").value;
    const r = await apiFetch("/api/admin/wordfilter", {
      method: "POST",
      body: JSON.stringify({ word, action }),
    });
    if (r.ok) {
      document.getElementById("wf-word").value = "";
      toast(`Added '${word}'`, "success");
      loadWordFilter();
    }
  };

  // Settings Save / Discard & Danger Zone
  document.getElementById("settings-reset-btn").onclick = () => {
    draftSettings = { ...originalSettings };
    renderSettings();
  };
  document.getElementById("settings-save-btn").onclick = async () => {
    const sensitive = ["maintenance_mode", "global_read_only", "require_encryption"];
    const diffs = [];
    for (const k of sensitive) {
      if (originalSettings[k] !== draftSettings[k]) {
        diffs.push(`${k}: ${originalSettings[k]} -> ${draftSettings[k]}`);
      }
    }
    if (diffs.length > 0) {
      const ok = await confirmModal({
        title: "Confirm security/access setting changes",
        body: diffs.join("\n"),
        confirmText: "Apply Changes",
      });
      if (!ok) return;
    }
    const r = await apiFetch("/api/admin/settings", {
      method: "PUT",
      body: JSON.stringify(draftSettings),
    });
    if (r.ok) {
      const data = await r.json();
      originalSettings = { ...data.settings };
      draftSettings = { ...data.settings };
      renderSettings();
      toast("Settings saved & applied live", "success");
    } else {
      const err = await r.json().catch(() => ({}));
      toast(err.detail || "Invalid setting value", "error");
    }
  };

  document.getElementById("danger-disconnect-btn").onclick = async () => {
    const res = await openFormModal({
      title: "Disconnect ALL Users?",
      desc: 'Type "DISCONNECT ALL" to drop every active chat connection.',
      danger: true,
      submitText: "Disconnect All",
      fields: [{ name: "confirm", label: "Confirmation text", required: true }],
    });
    if (!res) return;
    const r = await apiFetch("/api/admin/danger/disconnect-all", {
      method: "POST",
      body: JSON.stringify({ confirm: res.confirm }),
    });
    if (r.ok) { toast("Disconnected all users", "warning"); }
    else { const err = await r.json().catch(() => ({})); toast(err.detail || "Failed", "error"); }
  };

  document.getElementById("danger-clear-history-btn").onclick = async () => {
    const res = await openFormModal({
      title: "Clear ALL Message History?",
      desc: 'Type "CLEAR ALL HISTORY" to permanently delete all stored messages.',
      danger: true,
      submitText: "Clear All History",
      fields: [{ name: "confirm", label: "Confirmation text", required: true }],
    });
    if (!res) return;
    const r = await apiFetch("/api/admin/danger/clear-history", {
      method: "POST",
      body: JSON.stringify({ confirm: res.confirm }),
    });
    if (r.ok) { toast("All message history cleared", "warning"); }
    else { const err = await r.json().catch(() => ({})); toast(err.detail || "Failed", "error"); }
  };

  // Audit Log filter, pagination, CSV export
  document.getElementById("audit-search-btn").onclick = () => { auditPage = 1; loadAudit(); };
  document.getElementById("audit-prev-btn").onclick = () => { if (auditPage > 1) { auditPage -= 1; loadAudit(); } };
  document.getElementById("audit-next-btn").onclick = () => { auditPage += 1; loadAudit(); };
  document.getElementById("audit-export-btn").onclick = () => {
    const esc = (v) => {
      let s = String(v ?? "").replace(/"/g, '""');
      if (["=", "+", "-", "@"].includes(s[0])) s = "'" + s;
      return `"${s}"`;
    };
    const header = ["id", "ts", "actor", "action", "target", "ip", "detail"].join(",");
    const lines = auditItemsCache.map((a) =>
      [a.id, fmtTime(a.ts), a.actor_label, a.action, a.target, a.ip, a.detail].map(esc).join(",")
    );
    const blob = new Blob([[header, ...lines].join("\n")], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = "netchat-audit.csv";
    link.click();
    URL.revokeObjectURL(url);
  };

  // Auto-resume session if token is still valid
  if (authToken) {
    try {
      const resp = await fetch(apiUrl("/api/admin/me"), {
        headers: { Authorization: `Bearer ${authToken}` },
      });
      if (resp.ok) {
        const me = await resp.json();
        authRole = me.role;
        authExp = Number(me.expires_at || 0);
        enterShell();
        return;
      }
    } catch {}
    logout();
  }
}

function enterShell() {
  document.getElementById("admin-login-view").hidden = true;
  document.getElementById("admin-shell").hidden = false;
  applyRoleVisibility();
  scheduleAutoLogout();
  connectAdminWs();
  refreshReportsBadge();
  switchSection("overview");
}

initApp();
