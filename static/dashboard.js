(() => {
  const TOKEN_KEY = "netchat_admin_token";

  const loginGateEl = document.getElementById("dash-login");
  const mainEl = document.getElementById("dash-main");
  const loginFormEl = document.getElementById("dash-login-form");
  const passwordEl = document.getElementById("dash-password");
  const loginErrorEl = document.getElementById("dash-login-error");

  const wsStatusEl = document.getElementById("dash-ws-status");
  const statClientsEl = document.getElementById("stat-clients");
  const statBytesEl = document.getElementById("stat-bytes");
  const statUptimeEl = document.getElementById("stat-uptime");
  const statTotalConnsEl = document.getElementById("stat-total-conns");
  const connTbodyEl = document.getElementById("conn-tbody");
  const serverLogEl = document.getElementById("server-log");

  let ws = null;

  function setWsStatus(connected) {
    wsStatusEl.textContent = connected ? "Connected" : "Reconnecting...";
    wsStatusEl.className =
      "ws-badge " + (connected ? "ws-connected" : "ws-reconnecting");
  }

  function formatDuration(totalSec) {
    const s = Math.max(0, Math.floor(totalSec || 0));
    const hrs = String(Math.floor(s / 3600)).padStart(2, "0");
    const mins = String(Math.floor((s % 3600) / 60)).padStart(2, "0");
    const secs = String(s % 60).padStart(2, "0");
    return `${hrs}:${mins}:${secs}`;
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
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) return;
    try {
      const res = await fetch(`/api/admin/kick/${encodeURIComponent(nickname)}`, {
        method: "POST",
        headers: { Authorization: `Bearer ${token}` },
      });
      if (res.status === 401) {
        showLogin("Session expired. Please log in again.");
      }
    } catch {
      // Ignore transient errors
    }
  }

  function renderStats(stats) {
    if (!stats) return;
    statClientsEl.textContent = String(stats.current_connections ?? 0);
    statBytesEl.textContent = `${stats.total_bytes_in ?? 0} / ${stats.total_bytes_out ?? 0}`;
    statUptimeEl.textContent = formatDuration(stats.uptime ?? 0);
    statTotalConnsEl.textContent = String(stats.total_connections ?? 0);

    const conns = Array.isArray(stats.connections) ? stats.connections : [];
    connTbodyEl.replaceChildren();

    if (conns.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 9;
      td.className = "empty-cell";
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
      tdLat.className = "mono";
      tdLat.textContent =
        c.latency_ms !== null && c.latency_ms !== undefined
          ? `${c.latency_ms} ms`
          : "—";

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

      tr.appendChild(tdNick);
      tr.appendChild(tdKind);
      tr.appendChild(tdAddr);
      tr.appendChild(tdFor);
      tr.appendChild(tdIn);
      tr.appendChild(tdOut);
      tr.appendChild(tdLat);
      tr.appendChild(tdViol);
      tr.appendChild(tdAct);
      connTbodyEl.appendChild(tr);
    }
  }

  function renderLogs(logs) {
    if (!Array.isArray(logs)) return;
    serverLogEl.replaceChildren();
    for (const entry of logs.slice().reverse()) {
      const row = document.createElement("div");
      row.className = "log-line";

      const lvl = document.createElement("span");
      const levelLower = String(entry.level || "INFO").toLowerCase();
      lvl.className = `log-level log-${levelLower}`;
      lvl.textContent = entry.level || "INFO";

      const tsSpan = document.createElement("span");
      tsSpan.className = "log-ts mono";
      tsSpan.textContent = entry.ts || "";

      const msgSpan = document.createElement("span");
      msgSpan.textContent = entry.message || "";

      row.appendChild(lvl);
      row.appendChild(tsSpan);
      row.appendChild(msgSpan);
      serverLogEl.appendChild(row);
    }
  }

  function connectStatsWs() {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) {
      showLogin();
      return;
    }
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${protocol}//${window.location.host}/ws/stats?token=${encodeURIComponent(token)}`;
    ws = new WebSocket(url);

    ws.addEventListener("open", () => {
      setWsStatus(true);
    });

    ws.addEventListener("message", (ev) => {
      try {
        const data = JSON.parse(ev.data);
        renderStats(data.stats);
        renderLogs(data.logs);
      } catch {
        // Ignore malformed payloads
      }
    });

    ws.addEventListener("close", (ev) => {
      setWsStatus(false);
      if (ev.code === 1008) {
        showLogin("Admin authentication required.");
        return;
      }
      setTimeout(connectStatsWs, 1500);
    });

    ws.addEventListener("error", () => {
      ws.close();
    });
  }

  async function startDashboard() {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) {
      showLogin();
      return;
    }
    try {
      const res = await fetch("/api/stats", {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (res.status === 401) {
        showLogin("Session expired. Please log in again.");
        return;
      }
      if (res.ok) {
        renderStats(await res.json());
      }
    } catch {
      return;
    }
    loginGateEl.hidden = true;
    mainEl.hidden = false;
    connectStatsWs();
  }

  loginFormEl.addEventListener("submit", async (e) => {
    e.preventDefault();
    loginErrorEl.hidden = true;
    try {
      const res = await fetch("/api/admin/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: passwordEl.value }),
      });
      if (!res.ok) {
        showLogin("Invalid admin password.");
        return;
      }
      const data = await res.json();
      sessionStorage.setItem(TOKEN_KEY, data.token);
      passwordEl.value = "";
      startDashboard();
    } catch {
      showLogin("Could not reach server.");
    }
  });

  startDashboard();
})();
