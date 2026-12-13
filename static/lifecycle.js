import { initAppShell, toast } from "/static/js/ui.js";

(() => {
  const TOKEN_KEY = "netchat_admin_token";
  const MAX_EVENTS = 250;
  const stepCounts = { socket: 0, bind: 0, listen: 0, accept: 0, recv: 0, send: 0, close: 0 };
  const stepTimers = {};
  const connectedClients = new Map();
  const storedEvents = [];

  let isPaused = false;
  let lastSeenId = 0;
  let activeFilter = "all";
  let ws = null;
  const utf8Encoder = new TextEncoder();

  const loginGateEl = document.getElementById("lifecycle-login");
  const dashboardEl = document.getElementById("lifecycle-dashboard");
  const loginFormEl = document.getElementById("lifecycle-login-form");
  const passwordInputEl = document.getElementById("lifecycle-password");
  const loginErrorEl = document.getElementById("lifecycle-login-error");

  const wsPillEl = document.getElementById("ws-pill");
  const wsStatusEl = document.getElementById("ws-status");
  const pipeDotEl = document.getElementById("pipeline-dot");
  const tbodyEl = document.getElementById("event-tbody");
  const pauseBtn = document.getElementById("pause-btn");
  const exportCsvBtn = document.getElementById("export-csv-btn");
  const logSearchEl = document.getElementById("log-search");
  const clientsListEl = document.getElementById("clients-list");
  const clientsCountEl = document.getElementById("clients-count");

  function setWsStatus(connected) {
    wsStatusEl.textContent = connected ? "Connected" : "Reconnecting...";
    wsPillEl.className = "status-pill " + (connected ? "connected" : "disconnected");
  }

  function formatTime(isoTs) {
    if (!isoTs) return "";
    const d = new Date(isoTs);
    return Number.isNaN(d.getTime()) ? isoTs : d.toLocaleTimeString();
  }

  function lightUpStep(step) {
    if (!(step in stepCounts)) return;
    stepCounts[step] += 1;
    const countEl = document.getElementById(`count-${step}`);
    if (countEl) countEl.textContent = String(stepCounts[step]);

    const nodeEl = document.querySelector(`.pipe-node[data-step="${step}"]`);
    if (!nodeEl) return;
    nodeEl.classList.add("active");
    if (stepTimers[step]) clearTimeout(stepTimers[step]);
    stepTimers[step] = setTimeout(() => nodeEl.classList.remove("active"), 900);

    if (document.visibilityState === "visible" && pipeDotEl) {
      const idx = ["socket", "bind", "listen", "accept", "recv", "send", "close"].indexOf(step);
      pipeDotEl.classList.add("travel");
      pipeDotEl.style.left = `calc(${(idx / 6) * 86 + 7}%)`;
    }
  }

  function updateConnectedClients(ev) {
    if (ev.step === "accept" && ev.addr) {
      connectedClients.set(ev.addr, formatTime(ev.ts));
      renderConnectedClients();
    } else if (ev.step === "close" && ev.addr && ev.detail !== "server socket") {
      connectedClients.delete(ev.addr);
      renderConnectedClients();
    }
  }

  function renderConnectedClients() {
    clientsCountEl.textContent = String(connectedClients.size);
    clientsListEl.replaceChildren();
    if (connectedClients.size === 0) {
      const empty = document.createElement("li");
      empty.className = "muted";
      empty.style.textAlign = "center";
      empty.textContent = "No active TCP clients";
      clientsListEl.appendChild(empty);
      return;
    }
    for (const [addr, since] of connectedClients.entries()) {
      const li = document.createElement("li");
      const a = document.createElement("strong");
      a.className = "mono";
      a.textContent = addr;
      const s = document.createElement("span");
      s.className = "muted";
      s.style.fontSize = "12px";
      s.textContent = `Since ${since}`;
      li.append(a, s);
      clientsListEl.appendChild(li);
    }
  }

  function renderTable() {
    const q = logSearchEl.value.trim().toLowerCase();
    tbodyEl.replaceChildren();
    for (const ev of storedEvents) {
      if (activeFilter !== "all" && ev.step !== activeFilter) continue;
      if (q) {
        const hay = `${ev.addr || ""} ${ev.text || ""} ${ev.detail || ""}`.toLowerCase();
        if (!hay.includes(q)) continue;
      }

      const tr = document.createElement("tr");
      const tdTime = document.createElement("td");
      tdTime.className = "mono";
      tdTime.textContent = formatTime(ev.ts);

      const tdStep = document.createElement("td");
      const badge = document.createElement("span");
      badge.className = `step-badge step-${ev.step}`;
      badge.textContent = ev.step;
      tdStep.appendChild(badge);

      const tdAddr = document.createElement("td");
      tdAddr.className = "mono";
      tdAddr.textContent = ev.addr || "—";

      const tdBytes = document.createElement("td");
      tdBytes.className = "mono";
      tdBytes.textContent = ev.nbytes !== null && ev.nbytes !== undefined ? String(ev.nbytes) : "—";

      const tdRaw = document.createElement("td");
      tdRaw.className = "mono";
      tdRaw.textContent = ev.raw || (ev.detail ? `(${ev.detail})` : "—");

      const tdText = document.createElement("td");
      const mainText = document.createElement("div");
      mainText.textContent = ev.text !== null && ev.text !== undefined ? ev.text : "—";
      tdText.appendChild(mainText);

      if ((ev.step === "recv" || ev.step === "send") && typeof ev.text === "string" && /[^\x00-\x7F]/.test(ev.text)) {
        const charCount = [...ev.text].length;
        const byteCount = typeof ev.nbytes === "number" ? ev.nbytes : utf8Encoder.encode(ev.text).length;
        const chip = document.createElement("span");
        chip.className = "utf8-chip mono";
        chip.textContent = `${charCount} chars = ${byteCount} bytes`;
        tdText.appendChild(chip);
      }

      tr.append(tdTime, tdStep, tdAddr, tdBytes, tdRaw, tdText);
      tbodyEl.appendChild(tr);
    }
  }

  function handleEvent(ev) {
    if (!ev || typeof ev.id !== "number" || ev.id <= lastSeenId) return;
    lastSeenId = ev.id;
    lightUpStep(ev.step);
    updateConnectedClients(ev);
    if (!isPaused) {
      storedEvents.unshift(ev);
      if (storedEvents.length > MAX_EVENTS) storedEvents.pop();
      renderTable();
    }
  }

  function showLogin(errMsg) {
    sessionStorage.removeItem(TOKEN_KEY);
    dashboardEl.hidden = true;
    loginGateEl.hidden = false;
    if (errMsg) {
      loginErrorEl.textContent = errMsg;
      loginErrorEl.hidden = false;
    } else {
      loginErrorEl.hidden = true;
    }
  }

  async function loadServerInfo(token) {
    const res = await fetch("/api/server-info", { headers: { Authorization: `Bearer ${token}` } });
    if (res.status === 401) {
      showLogin("Session expired. Please log in again.");
      return false;
    }
    if (!res.ok) return false;
    const info = await res.json();
    document.getElementById("info-family").textContent = info.address_family;
    document.getElementById("info-type").textContent = info.socket_type;
    document.getElementById("info-bind").textContent = `${info.host}:${info.tcp_port}`;
    document.getElementById("info-backlog").textContent = String(info.backlog);
    return true;
  }

  function connectWebSocket() {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) return showLogin();
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(`${protocol}//${window.location.host}/ws/events?token=${encodeURIComponent(token)}`);
    ws.addEventListener("open", () => setWsStatus(true));
    ws.addEventListener("message", (msg) => {
      try {
        handleEvent(JSON.parse(msg.data));
      } catch {
        // Ignore
      }
    });
    ws.addEventListener("close", (ev) => {
      setWsStatus(false);
      if (ev.code === 1008) return showLogin("Admin authentication required.");
      setTimeout(connectWebSocket, 1500);
    });
  }

  async function startPanel() {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) return showLogin();
    if (!(await loadServerInfo(token))) return;
    loginGateEl.hidden = true;
    dashboardEl.hidden = false;
    connectWebSocket();
  }

  loginFormEl.addEventListener("submit", async (e) => {
    e.preventDefault();
    loginErrorEl.hidden = true;
    const res = await fetch("/api/admin/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: passwordInputEl.value }),
    });
    if (!res.ok) return showLogin("Invalid admin password.");
    const data = await res.json();
    sessionStorage.setItem(TOKEN_KEY, data.token);
    passwordInputEl.value = "";
    startPanel();
  });

  document.getElementById("step-chips").addEventListener("click", (e) => {
    const btn = e.target.closest(".chip-btn");
    if (!btn) return;
    activeFilter = btn.dataset.filter;
    document.querySelectorAll("#step-chips .chip-btn").forEach((b) => b.classList.toggle("active", b === btn));
    renderTable();
  });

  logSearchEl.addEventListener("input", renderTable);

  pauseBtn.addEventListener("click", () => {
    isPaused = !isPaused;
    pauseBtn.textContent = isPaused ? "Resume" : "Pause";
    pauseBtn.classList.toggle("btn-warn", isPaused);
  });

  exportCsvBtn.addEventListener("click", () => {
    const rows = [["id", "ts", "step", "addr", "nbytes", "detail", "text"]];
    for (const ev of storedEvents) {
      rows.push([ev.id, ev.ts, ev.step, ev.addr || "", ev.nbytes ?? "", ev.detail || "", ev.text || ""]);
    }
    const csv = rows.map((r) => r.map((v) => `"${String(v).replace(/"/g, '""')}"`).join(",")).join("\n");
    const blob = new Blob([csv], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "netchat-socket-events.csv";
    a.click();
    URL.revokeObjectURL(url);
    toast("Exported socket events CSV", "success");
  });

  initAppShell();
  startPanel();
})();
