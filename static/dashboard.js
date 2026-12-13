import { confirmModal, initAppShell, toast } from "/static/js/ui.js";

(() => {
  const TOKEN_KEY = "netchat_admin_token";

  const loginGateEl = document.getElementById("dash-login");
  const mainEl = document.getElementById("dash-main");
  const loginFormEl = document.getElementById("dash-login-form");
  const passwordEl = document.getElementById("dash-password");
  const loginErrorEl = document.getElementById("dash-login-error");

  const wsPillEl = document.getElementById("dash-ws-pill");
  const wsStatusEl = document.getElementById("dash-ws-status");
  const statClientsEl = document.getElementById("stat-clients");
  const statBytesEl = document.getElementById("stat-bytes");
  const statUptimeEl = document.getElementById("stat-uptime");
  const statViolationsEl = document.getElementById("stat-violations");
  const connTbodyEl = document.getElementById("conn-tbody");
  const serverLogEl = document.getElementById("server-log");
  const logFilterEl = document.getElementById("log-level-filter");

  const histClients = [];
  const histBytes = [];
  const histViol = [];
  let sortKey = "nickname";
  let sortAsc = true;
  let lastStats = null;
  let lastLogs = [];
  let ws = null;

  function setWsStatus(connected) {
    wsStatusEl.textContent = connected ? "Connected" : "Reconnecting...";
    wsPillEl.className = "status-pill " + (connected ? "connected" : "disconnected");
  }

  function formatDuration(totalSec) {
    const s = Math.max(0, Math.floor(totalSec || 0));
    const hrs = String(Math.floor(s / 3600)).padStart(2, "0");
    const mins = String(Math.floor((s % 3600) / 60)).padStart(2, "0");
    const secs = String(s % 60).padStart(2, "0");
    return `${hrs}:${mins}:${secs}`;
  }

  function drawSparkline(svgId, values, color) {
    const svg = document.getElementById(svgId);
    if (!svg || values.length < 2) return;
    const min = Math.min(...values);
    const max = Math.max(...values, min + 1);
    const pts = values.map((v, i) => {
      const x = (i / (values.length - 1)) * 62 + 1;
      const y = 22 - ((v - min) / (max - min)) * 18;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    });
    svg.replaceChildren();
    const poly = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
    poly.setAttribute("fill", "none");
    poly.setAttribute("stroke", color);
    poly.setAttribute("stroke-width", "2");
    poly.setAttribute("points", pts.join(" "));
    svg.appendChild(poly);
  }

  function showLogin(errMsg) {
    sessionStorage.removeItem(TOKEN_KEY);
    mainEl.hidden = true;
    loginGateEl.hidden = false;
    if (errMsg) {
      loginErrorEl.textContent = errMsg;
      loginErrorEl.hidden = false;
    } else {
      loginErrorEl.hidden = true;
    }
  }

  async function kickUser(nickname) {
    const ok = await confirmModal({
      title: `Kick ${nickname}?`,
      body: `This will immediately close ${nickname}'s connection.`,
      confirmText: "Kick",
      danger: true,
    });
    if (!ok) return;
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) return;
    const res = await fetch(`/api/admin/kick/${encodeURIComponent(nickname)}`, {
      method: "POST",
      headers: { Authorization: `Bearer ${token}` },
    });
    if (res.status === 401) return showLogin("Session expired.");
    if (res.ok) toast(`Kicked ${nickname}`, "success");
  }

  function renderStats(stats) {
    if (!stats) return;
    lastStats = stats;
    const conns = Array.isArray(stats.connections) ? [...stats.connections] : [];
    const totalViol = conns.reduce((acc, c) => acc + (c.violations || 0), 0);

    statClientsEl.textContent = String(stats.current_connections ?? 0);
    statBytesEl.textContent = `${stats.total_bytes_in ?? 0} / ${stats.total_bytes_out ?? 0}`;
    statUptimeEl.textContent = formatDuration(stats.uptime ?? 0);
    statViolationsEl.textContent = String(totalViol);

    histClients.push(stats.current_connections ?? 0);
    histBytes.push((stats.total_bytes_in ?? 0) + (stats.total_bytes_out ?? 0));
    histViol.push(totalViol);
    if (histClients.length > 20) histClients.shift();
    if (histBytes.length > 20) histBytes.shift();
    if (histViol.length > 20) histViol.shift();

    drawSparkline("spark-clients", histClients, "#22D3EE");
    drawSparkline("spark-bytes", histBytes, "#6366F1");
    drawSparkline("spark-viol", histViol, "#F87171");

    conns.sort((a, b) => {
      const av = a[sortKey] ?? "";
      const bv = b[sortKey] ?? "";
      if (typeof av === "number" && typeof bv === "number") return sortAsc ? av - bv : bv - av;
      return sortAsc ? String(av).localeCompare(String(bv)) : String(bv).localeCompare(String(av));
    });

    connTbodyEl.replaceChildren();
    if (conns.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 9;
      td.className = "muted";
      td.style.textAlign = "center";
      td.textContent = "No active connections";
      tr.appendChild(td);
      connTbodyEl.appendChild(tr);
      return;
    }

    for (const c of conns) {
      const tr = document.createElement("tr");

      const tdNick = document.createElement("td");
      tdNick.textContent = c.nickname;

      const tdKind = document.createElement("td");
      const badge = document.createElement("span");
      const isWs = c.kind === "websocket";
      badge.className = "step-badge " + (isWs ? "kind-ws" : "kind-tcp");
      badge.textContent = isWs ? "WebSocket" : "TCP";
      tdKind.appendChild(badge);

      const tdAddr = document.createElement("td");
      tdAddr.className = "mono";
      tdAddr.textContent = c.addr || "—";

      const tdFor = document.createElement("td");
      tdFor.className = "mono";
      tdFor.textContent = formatDuration(c.connected_for);

      const tdIn = document.createElement("td");
      tdIn.className = "mono";
      tdIn.textContent = String(c.bytes_in ?? 0);

      const tdOut = document.createElement("td");
      tdOut.className = "mono";
      tdOut.textContent = String(c.bytes_out ?? 0);

      const tdLat = document.createElement("td");
      if (c.latency_ms !== null && c.latency_ms !== undefined) {
        const chip = document.createElement("span");
        chip.className =
          "lat-chip mono " +
          (c.latency_ms < 50 ? "lat-good" : c.latency_ms < 150 ? "lat-warn" : "lat-bad");
        chip.textContent = `${c.latency_ms} ms`;
        tdLat.appendChild(chip);
      } else {
        tdLat.textContent = "—";
      }

      const tdViol = document.createElement("td");
      tdViol.className = "mono";
      tdViol.textContent = String(c.violations ?? 0);

      const tdAct = document.createElement("td");
      const kickBtn = document.createElement("button");
      kickBtn.type = "button";
      kickBtn.className = "btn-mini btn-warn";
      kickBtn.textContent = "Kick";
      kickBtn.addEventListener("click", () => kickUser(c.nickname));
      tdAct.appendChild(kickBtn);

      tr.append(tdNick, tdKind, tdAddr, tdFor, tdIn, tdOut, tdLat, tdViol, tdAct);
      connTbodyEl.appendChild(tr);
    }
  }

  function renderLogs(logs) {
    lastLogs = logs;
    const filter = logFilterEl.value;
    serverLogEl.replaceChildren();
    for (const entry of logs.slice().reverse()) {
      const lvlStr = String(entry.level || "INFO").toUpperCase();
      if (filter === "INFO" && lvlStr !== "INFO") continue;
      if (filter === "WARN" && lvlStr === "INFO") continue;

      const row = document.createElement("div");
      row.className = "log-line";
      const lvl = document.createElement("span");
      lvl.className = `log-level log-${lvlStr.toLowerCase()}`;
      lvl.textContent = lvlStr;
      const tsSpan = document.createElement("span");
      tsSpan.className = "muted mono";
      tsSpan.textContent = entry.ts || "";
      const msgSpan = document.createElement("span");
      msgSpan.textContent = entry.message || "";
      row.append(lvl, tsSpan, msgSpan);
      serverLogEl.appendChild(row);
    }
  }

  function connectStatsWs() {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) return showLogin();
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(`${protocol}//${window.location.host}/ws/stats?token=${encodeURIComponent(token)}`);
    ws.addEventListener("open", () => setWsStatus(true));
    ws.addEventListener("message", (ev) => {
      try {
        const data = JSON.parse(ev.data);
        renderStats(data.stats);
        renderLogs(data.logs || []);
      } catch {
        // Ignore
      }
    });
    ws.addEventListener("close", (ev) => {
      setWsStatus(false);
      if (ev.code === 1008) return showLogin("Admin authentication required.");
      setTimeout(connectStatsWs, 1500);
    });
  }

  async function startDashboard() {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) return showLogin();
    const res = await fetch("/api/stats", { headers: { Authorization: `Bearer ${token}` } });
    if (res.status === 401) return showLogin("Session expired.");
    if (res.ok) renderStats(await res.json());
    loginGateEl.hidden = true;
    mainEl.hidden = false;
    connectStatsWs();
  }

  loginFormEl.addEventListener("submit", async (e) => {
    e.preventDefault();
    loginErrorEl.hidden = true;
    const res = await fetch("/api/admin/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: passwordEl.value }),
    });
    if (!res.ok) return showLogin("Invalid admin password.");
    const data = await res.json();
    sessionStorage.setItem(TOKEN_KEY, data.token);
    passwordEl.value = "";
    startDashboard();
  });

  document.querySelectorAll(".sortable-th").forEach((th) => {
    th.addEventListener("click", () => {
      const k = th.dataset.sort;
      if (sortKey === k) sortAsc = !sortAsc;
      else {
        sortKey = k;
        sortAsc = true;
      }
      if (lastStats) renderStats(lastStats);
    });
  });

  logFilterEl.addEventListener("change", () => renderLogs(lastLogs));

  initAppShell();
  startDashboard();
})();
