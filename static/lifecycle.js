(() => {
  const MAX_ROWS = 250;
  const stepCounts = {
    socket: 0,
    bind: 0,
    listen: 0,
    accept: 0,
    recv: 0,
    send: 0,
    close: 0,
  };
  const stepTimers = {};
  const connectedClients = new Map(); // addr -> timestamp string

  let isPaused = false;
  let lastSeenId = 0;
  let ws = null;
  const utf8Encoder = new TextEncoder();

  const TOKEN_KEY = "netchat_admin_token";
  const loginGateEl = document.getElementById("lifecycle-login");
  const dashboardEl = document.getElementById("lifecycle-dashboard");
  const loginFormEl = document.getElementById("lifecycle-login-form");
  const passwordInputEl = document.getElementById("lifecycle-password");
  const loginErrorEl = document.getElementById("lifecycle-login-error");

  const wsStatusEl = document.getElementById("ws-status");
  const tbodyEl = document.getElementById("event-tbody");
  const pauseBtn = document.getElementById("pause-btn");
  const clientsListEl = document.getElementById("clients-list");
  const clientsCountEl = document.getElementById("clients-count");

  function setWsStatus(connected) {
    wsStatusEl.textContent = connected ? "Connected" : "Reconnecting...";
    wsStatusEl.className =
      "ws-badge " + (connected ? "ws-connected" : "ws-reconnecting");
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
    if (countEl) {
      countEl.textContent = String(stepCounts[step]);
    }
    const boxEl = document.querySelector(`.step-box[data-step="${step}"]`);
    if (!boxEl) return;

    boxEl.classList.add("active");
    if (stepTimers[step]) {
      clearTimeout(stepTimers[step]);
    }
    stepTimers[step] = setTimeout(() => {
      boxEl.classList.remove("active");
    }, 1000);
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
      empty.className = "empty-state";
      empty.textContent = "No active TCP clients";
      clientsListEl.appendChild(empty);
      return;
    }

    for (const [addr, since] of connectedClients.entries()) {
      const li = document.createElement("li");
      const addrSpan = document.createElement("span");
      addrSpan.className = "client-addr";
      addrSpan.textContent = addr;

      const sinceSpan = document.createElement("span");
      sinceSpan.className = "client-since";
      sinceSpan.textContent = `Connected since ${since}`;

      li.appendChild(addrSpan);
      li.appendChild(sinceSpan);
      clientsListEl.appendChild(li);
    }
  }

  function addEventRow(ev) {
    const tr = document.createElement("tr");

    // Time
    const tdTime = document.createElement("td");
    tdTime.className = "mono";
    tdTime.textContent = formatTime(ev.ts);

    // Step badge
    const tdStep = document.createElement("td");
    const badge = document.createElement("span");
    badge.className = `step-badge step-${ev.step}`;
    badge.textContent = ev.step;
    tdStep.appendChild(badge);

    // Client IP:port
    const tdAddr = document.createElement("td");
    tdAddr.className = "mono";
    tdAddr.textContent = ev.addr || "—";

    // Bytes
    const tdBytes = document.createElement("td");
    tdBytes.className = "mono";
    tdBytes.textContent = ev.nbytes !== null && ev.nbytes !== undefined ? String(ev.nbytes) : "—";

    // Raw bytes
    const tdRaw = document.createElement("td");
    tdRaw.className = "mono";
    tdRaw.textContent = ev.raw || (ev.detail ? `(${ev.detail})` : "—");

    // Decoded UTF-8 text + non-ASCII char vs byte note
    const tdText = document.createElement("td");
    const mainText = document.createElement("div");
    mainText.textContent = ev.text !== null && ev.text !== undefined ? ev.text : "—";
    tdText.appendChild(mainText);

    if (
      (ev.step === "recv" || ev.step === "send") &&
      typeof ev.text === "string" &&
      /[^\x00-\x7F]/.test(ev.text)
    ) {
      const charCount = [...ev.text].length;
      const byteCount =
        typeof ev.nbytes === "number"
          ? ev.nbytes
          : utf8Encoder.encode(ev.text).length;
      const note = document.createElement("div");
      note.className = "utf8-note";
      note.textContent = `${charCount} characters = ${byteCount} bytes`;
      tdText.appendChild(note);
    }

    tr.appendChild(tdTime);
    tr.appendChild(tdStep);
    tr.appendChild(tdAddr);
    tr.appendChild(tdBytes);
    tr.appendChild(tdRaw);
    tr.appendChild(tdText);

    // Insert newest row at the top
    tbodyEl.prepend(tr);
    while (tbodyEl.children.length > MAX_ROWS) {
      tbodyEl.removeChild(tbodyEl.lastChild);
    }
  }

  function handleEvent(ev) {
    if (!ev || typeof ev.id !== "number") return;
    if (ev.id <= lastSeenId) return;
    lastSeenId = ev.id;

    lightUpStep(ev.step);
    updateConnectedClients(ev);
    if (!isPaused) {
      addEventRow(ev);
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
    try {
      const res = await fetch("/api/server-info", {
        headers: { Authorization: `Bearer ${token}` },
      });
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
    } catch {
      return false;
    }
  }

  function connectWebSocket() {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) {
      showLogin();
      return;
    }
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${protocol}//${window.location.host}/ws/events?token=${encodeURIComponent(token)}`;
    ws = new WebSocket(url);

    ws.addEventListener("open", () => {
      setWsStatus(true);
    });

    ws.addEventListener("message", (msg) => {
      try {
        const ev = JSON.parse(msg.data);
        handleEvent(ev);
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
      setTimeout(connectWebSocket, 1500);
    });

    ws.addEventListener("error", () => {
      ws.close();
    });
  }

  async function startPanel() {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) {
      showLogin();
      return;
    }
    const ok = await loadServerInfo(token);
    if (!ok) return;
    loginGateEl.hidden = true;
    dashboardEl.hidden = false;
    connectWebSocket();
  }

  loginFormEl.addEventListener("submit", async (e) => {
    e.preventDefault();
    loginErrorEl.hidden = true;
    try {
      const res = await fetch("/api/admin/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: passwordInputEl.value }),
      });
      if (!res.ok) {
        showLogin("Invalid admin password.");
        return;
      }
      const data = await res.json();
      sessionStorage.setItem(TOKEN_KEY, data.token);
      passwordInputEl.value = "";
      startPanel();
    } catch {
      showLogin("Could not reach server.");
    }
  });

  pauseBtn.addEventListener("click", () => {
    isPaused = !isPaused;
    pauseBtn.textContent = isPaused ? "Resume" : "Pause";
    pauseBtn.classList.toggle("paused", isPaused);
  });

  startPanel();
})();
