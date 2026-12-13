import { initAppShell, toast } from "/static/js/ui.js";

(() => {
  const TOKEN_KEY = "netchat_admin_token";

  const loginGateEl = document.getElementById("lab-login");
  const mainEl = document.getElementById("lab-main");
  const loginFormEl = document.getElementById("lab-login-form");
  const passwordEl = document.getElementById("lab-password");
  const loginErrorEl = document.getElementById("lab-login-error");

  const wsPillEl = document.getElementById("lab-ws-pill");
  const wsStatusEl = document.getElementById("lab-ws-status");
  const tabUnderlineEl = document.getElementById("tab-underline");
  const labOsEl = document.getElementById("lab-os");
  const tabBtns = document.querySelectorAll(".tab-btn");

  const tablePanelEl = document.getElementById("lab-table-panel");
  const tableTitleEl = document.getElementById("table-title");
  const tableRefreshBtn = document.getElementById("table-refresh-btn");
  const tableWarningEl = document.getElementById("table-warning");
  const theadEl = document.getElementById("lab-thead");
  const tbodyEl = document.getElementById("lab-tbody");

  const termPanelEl = document.getElementById("lab-term-panel");
  const termTitleEl = document.getElementById("term-title");
  const hostWrapEl = document.getElementById("host-wrap");
  const hostInputEl = document.getElementById("host-input");
  const runBtn = document.getElementById("run-tool-btn");
  const spinnerEl = document.getElementById("run-spinner");
  const runLabelEl = document.getElementById("run-label");
  const copyBtn = document.getElementById("copy-term-btn");
  const clearBtn = document.getElementById("clear-term-btn");
  const toolErrorEl = document.getElementById("tool-error");
  const termOutputEl = document.getElementById("term-output");

  const pingSummaryEl = document.getElementById("ping-summary");
  const pingSentEl = document.getElementById("ping-sent");
  const pingRecvEl = document.getElementById("ping-recv");
  const pingLossEl = document.getElementById("ping-loss");
  const pingRttEl = document.getElementById("ping-rtt");
  const howToReadEl = document.getElementById("how-to-read");

  // Handshake Lab elements
  const hsPanelEl = document.getElementById("lab-handshake-panel");
  const hsPlayBtn = document.getElementById("hs-play-btn");
  const hsPauseBtn = document.getElementById("hs-pause-btn");
  const hsStepBtn = document.getElementById("hs-step-btn");
  const hsResetBtn = document.getElementById("hs-reset-btn");
  const hsProbeBtn = document.getElementById("hs-probe-btn");
  const hsClientStateEl = document.getElementById("hs-client-state");
  const hsServerStateEl = document.getElementById("hs-server-state");
  const hsExplainEl = document.getElementById("hs-explain");
  const hsRttBadgeEl = document.getElementById("hs-rtt-badge");
  const hsProbeResultsEl = document.getElementById("hs-probe-results");
  const hsProbeSummaryEl = document.getElementById("hs-probe-summary");
  const hsProbeChartEl = document.getElementById("hs-probe-chart");

  // WebSocket Inspector & Experiment elements
  const wsPanelEl = document.getElementById("lab-ws-panel");
  const wsRefreshBtn = document.getElementById("ws-refresh-btn");
  const wsReqPreEl = document.getElementById("ws-req-pre");
  const wsResPreEl = document.getElementById("ws-res-pre");
  const wsAcceptFormulaEl = document.getElementById("ws-accept-formula");
  const wsExpBtn = document.getElementById("ws-exp-btn");
  const wsExpResultsEl = document.getElementById("ws-exp-results");
  const expHttpAvgEl = document.getElementById("exp-http-avg");
  const expWsAvgEl = document.getElementById("exp-ws-avg");
  const expHttpChartEl = document.getElementById("exp-http-chart");
  const expWsChartEl = document.getElementById("exp-ws-chart");

  // Backlog Lab elements
  const blPanelEl = document.getElementById("lab-backlog-panel");
  const blBacklogSlider = document.getElementById("bl-backlog-slider");
  const blClientsSlider = document.getElementById("bl-clients-slider");
  const blBacklogValEl = document.getElementById("bl-backlog-val");
  const blClientsValEl = document.getElementById("bl-clients-val");
  const blModeSelect = document.getElementById("bl-mode-select");
  const blRunBtn = document.getElementById("bl-run-btn");
  const blErrorEl = document.getElementById("bl-error");
  const blDotsEl = document.getElementById("bl-dots");
  const blSlotsLabelEl = document.getElementById("bl-slots-label");
  const blSlotsEl = document.getElementById("bl-slots");
  const blSummaryEl = document.getElementById("bl-summary");
  const blTbodyEl = document.getElementById("bl-tbody");

  let pendingWsPongResolve = null;
  let labWs = null;

  // Frame Viewer elements
  const framePanelEl = document.getElementById("lab-frame-panel");
  const frameClientSelect = document.getElementById("frame-client-select");
  const frameArpBtn = document.getElementById("frame-arp-btn");
  const frameMediaToggle = document.getElementById("frame-media-toggle");
  const frameArpNoteEl = document.getElementById("frame-arp-note");
  const frameExplainEl = document.getElementById("frame-explain");
  const fvDstMacEl = document.getElementById("fv-dst-mac");
  const fvSrcMacEl = document.getElementById("fv-src-mac");
  const fvSrcIpEl = document.getElementById("fv-src-ip");
  const fvDstIpEl = document.getElementById("fv-dst-ip");
  const fvSrcPortEl = document.getElementById("fv-src-port");
  const fvDstPortEl = document.getElementById("fv-dst-port");
  let frameMedia = "wired";
  let frameClients = [];

  const HOW_TO_READ = {
    interfaces:
      "Shows each network adapter on the server, its IPv4 address, subnet mask, hardware MAC address, link status (Up/Down), and link speed.",
    ports:
      "LISTEN means a socket has called listen() and is waiting for incoming TCP connections. Ports 8000 (Web/WebSocket) and 55555 (Raw TCP) belong to NetChat.",
    arp:
      "ARP maps local IPv4 addresses to physical MAC addresses on the same LAN segment. Dynamic entries expire automatically; static entries are fixed.",
    routes:
      "The routing table decides where packets go next. Look for 0.0.0.0 (or default) to find the default gateway router.",
    ping:
      "Ping sends ICMP Echo Requests. Time (ms) is the round-trip latency; TTL (Time To Live) limits how many router hops a packet can cross before being dropped.",
    trace:
      "Traceroute lists each router hop on the path to the target. A '*' means that hop did not reply with ICMP Time Exceeded within the timeout (often firewall-filtered).",
    handshake:
      "TCP establishes a reliable connection with SYN, SYN-ACK, and ACK before any data flows, and tears it down cleanly with FIN and ACK.",
    websocket:
      "WebSocket starts as a standard HTTP/1.1 GET request with Upgrade: websocket, switches to 101 Switching Protocols, and then reuses one persistent TCP socket.",
    backlog:
      "Linux often queues up to backlog+1 connections and drops the rest (timeout), while Windows/macOS often refuse excess connections immediately.",
    frame:
      "An Ethernet frame wraps the IPv4 packet, which wraps the TCP segment, which carries your UTF-8 chat JSON payload. Fields marked '?' are handled by the OS kernel/NIC and visible in Wireshark.",
  };

  let activeTab = "interfaces";
  let ws = null;
  let running = false;
  let currentLines = [];

  function setWsStatus(connected) {
    wsStatusEl.textContent = connected ? "Connected" : "Reconnecting...";
    wsPillEl.className = "status-pill " + (connected ? "connected" : "disconnected");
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

  function setRunning(isRunning) {
    running = isRunning;
    runBtn.disabled = isRunning;
    spinnerEl.hidden = !isRunning;
    runLabelEl.textContent = isRunning ? "Running..." : "Run";
  }

  function isValidHost(host) {
    if (!host || host.startsWith("-")) return false;
    return /^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$/.test(host) ||
      /^([0-9a-fA-F:]+)$/.test(host);
  }

  function parsePingSummary(text) {
    let sent = "—";
    let recv = "—";
    let loss = "—";
    let rtt = "—";

    const winPkt = text.match(/Sent\s*=\s*(\d+),\s*Received\s*=\s*(\d+),\s*Lost\s*=\s*\d+\s*\((\d+%)/i);
    if (winPkt) {
      sent = winPkt[1];
      recv = winPkt[2];
      loss = winPkt[3];
    } else {
      const nixPkt = text.match(/(\d+)\s+packets transmitted,\s*(\d+)\s+(?:packets\s+)?received.*?(\d+(?:\.\d+)?%)\s+packet loss/i);
      if (nixPkt) {
        sent = nixPkt[1];
        recv = nixPkt[2];
        loss = nixPkt[3];
      }
    }

    const winRtt = text.match(/Minimum\s*=\s*(\d+ms),\s*Maximum\s*=\s*(\d+ms),\s*Average\s*=\s*(\d+ms)/i);
    if (winRtt) {
      rtt = `${winRtt[1]} / ${winRtt[3]} / ${winRtt[2]}`;
    } else {
      const nixRtt = text.match(/min\/avg\/max(?:\/mdev)?\s*=\s*([\d.]+)\/([\d.]+)\/([\d.]+)/i);
      if (nixRtt) {
        rtt = `${nixRtt[1]}ms / ${nixRtt[2]}ms / ${nixRtt[3]}ms`;
      }
    }

    pingSentEl.textContent = sent;
    pingRecvEl.textContent = recv;
    pingLossEl.textContent = loss;
    pingRttEl.textContent = rtt;
  }

  function renderTableHeaders(cols) {
    const tr = document.createElement("tr");
    for (const col of cols) {
      const th = document.createElement("th");
      th.textContent = col;
      tr.appendChild(th);
    }
    theadEl.replaceChildren(tr);
  }

  async function loadInterfaces() {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) return;
    tableWarningEl.hidden = true;
    const res = await fetch("/api/nettools/interfaces", {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (res.status === 401) {
      showLogin("Session expired. Please log in again.");
      return;
    }
    const data = await res.json();
    labOsEl.textContent = data.os || "Unknown";
    renderTableHeaders(["Name", "IPv4", "Netmask", "MAC", "Status", "Speed (Mbps)"]);
    tbodyEl.replaceChildren();
    for (const iface of data.interfaces || []) {
      const tr = document.createElement("tr");
      const values = [
        iface.name,
        iface.ipv4,
        iface.netmask,
        iface.mac,
        iface.is_up ? "UP" : "DOWN",
        String(iface.speed_mbps ?? 0),
      ];
      for (const v of values) {
        const td = document.createElement("td");
        td.className = "mono";
        td.textContent = v;
        tr.appendChild(td);
      }
      tbodyEl.appendChild(tr);
    }
  }

  async function loadPorts() {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) return;
    tableWarningEl.hidden = true;
    const res = await fetch("/api/nettools/ports", {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (res.status === 401) {
      showLogin("Session expired. Please log in again.");
      return;
    }
    const data = await res.json();
    labOsEl.textContent = data.os || "Unknown";
    if (data.warning) {
      tableWarningEl.textContent = data.warning;
      tableWarningEl.hidden = false;
    }
    renderTableHeaders(["Local Address", "Port", "PID", "Service"]);
    tbodyEl.replaceChildren();
    for (const p of data.ports || []) {
      const tr = document.createElement("tr");
      if (p.service) {
        tr.className = "netchat-port-row";
      }
      const values = [
        p.local_addr || "0.0.0.0",
        String(p.port),
        p.pid !== null && p.pid !== undefined ? String(p.pid) : "—",
        p.service || "—",
      ];
      for (const v of values) {
        const td = document.createElement("td");
        td.className = "mono";
        td.textContent = v;
        tr.appendChild(td);
      }
      tbodyEl.appendChild(tr);
    }
  }

  function switchTab(tabName) {
    activeTab = tabName;
    for (const btn of tabBtns) {
      const isAct = btn.dataset.tab === tabName;
      btn.classList.toggle("active", isAct);
      if (isAct && tabUnderlineEl) {
        tabUnderlineEl.style.left = `${btn.offsetLeft}px`;
        tabUnderlineEl.style.width = `${btn.offsetWidth}px`;
      }
    }
    howToReadEl.textContent = HOW_TO_READ[tabName] || "";
    toolErrorEl.hidden = true;

    if (tabName === "interfaces" || tabName === "ports") {
      tablePanelEl.hidden = false;
      termPanelEl.hidden = true;
      hsPanelEl.hidden = true;
      wsPanelEl.hidden = true;
      blPanelEl.hidden = true;
      framePanelEl.hidden = true;
      tableTitleEl.textContent =
        tabName === "interfaces" ? "Network Interfaces" : "Listening Ports (LISTEN)";
      if (tabName === "interfaces") loadInterfaces();
      else loadPorts();
    } else if (tabName === "handshake") {
      tablePanelEl.hidden = true;
      termPanelEl.hidden = true;
      hsPanelEl.hidden = false;
      wsPanelEl.hidden = true;
      blPanelEl.hidden = true;
      framePanelEl.hidden = true;
    } else if (tabName === "websocket") {
      tablePanelEl.hidden = true;
      termPanelEl.hidden = true;
      hsPanelEl.hidden = true;
      wsPanelEl.hidden = false;
      blPanelEl.hidden = true;
      framePanelEl.hidden = true;
      loadWsUpgrades();
    } else if (tabName === "backlog") {
      tablePanelEl.hidden = true;
      termPanelEl.hidden = true;
      hsPanelEl.hidden = true;
      wsPanelEl.hidden = true;
      blPanelEl.hidden = false;
      framePanelEl.hidden = true;
      connectBacklogWs();
    } else if (tabName === "frame") {
      tablePanelEl.hidden = true;
      termPanelEl.hidden = true;
      hsPanelEl.hidden = true;
      wsPanelEl.hidden = true;
      blPanelEl.hidden = true;
      framePanelEl.hidden = false;
      loadFrameInfo();
    } else {
      tablePanelEl.hidden = true;
      termPanelEl.hidden = false;
      hsPanelEl.hidden = true;
      wsPanelEl.hidden = true;
      blPanelEl.hidden = true;
      framePanelEl.hidden = true;
      const titles = {
        arp: "ARP Table",
        routes: "Routing Table",
        ping: "Ping (4 packets)",
        trace: "Traceroute (max 15 hops)",
      };
      termTitleEl.textContent = titles[tabName] || tabName;
      hostWrapEl.hidden = !(tabName === "ping" || tabName === "trace");
      pingSummaryEl.hidden = tabName !== "ping";
    }
  }

  function connectWs() {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) {
      showLogin();
      return;
    }
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${protocol}//${window.location.host}/ws/nettools?token=${encodeURIComponent(token)}`;
    ws = new WebSocket(url);

    ws.addEventListener("open", () => {
      setWsStatus(true);
    });

    ws.addEventListener("message", (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "pong") {
          if (pendingWsPongResolve) {
            const resolve = pendingWsPongResolve;
            pendingWsPongResolve = null;
            resolve();
          }
          return;
        }
        if (typeof msg.line === "string") {
          currentLines.push(msg.line);
          termOutputEl.textContent = currentLines.join("\n");
          termOutputEl.scrollTop = termOutputEl.scrollHeight;
          if (activeTab === "ping") {
            parsePingSummary(termOutputEl.textContent);
          }
        }
        if (msg.done) {
          setRunning(false);
        }
      } catch {
        // Ignore malformed payloads
      }
    });

    ws.addEventListener("close", (ev) => {
      setWsStatus(false);
      setRunning(false);
      if (ev.code === 1008) {
        showLogin("Admin authentication required.");
        return;
      }
      setTimeout(connectWs, 1500);
    });
  }

  runBtn.addEventListener("click", () => {
    if (running || !ws || ws.readyState !== WebSocket.OPEN) return;
    toolErrorEl.hidden = true;

    let host = null;
    if (activeTab === "ping" || activeTab === "trace") {
      host = hostInputEl.value.trim();
      if (!isValidHost(host)) {
        toolErrorEl.textContent = "Enter a valid IPv4/IPv6 address or hostname (cannot start with '-').";
        toolErrorEl.hidden = false;
        return;
      }
    }

    currentLines = [];
    termOutputEl.textContent = "";
    if (activeTab === "ping") {
      parsePingSummary("");
    }
    setRunning(true);
    ws.send(JSON.stringify({ tool: activeTab, host }));
  });

  clearBtn.addEventListener("click", () => {
    currentLines = [];
    termOutputEl.textContent = "";
    if (activeTab === "ping") parsePingSummary("");
  });

  copyBtn.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(termOutputEl.textContent);
      copyBtn.textContent = "Copied";
      setTimeout(() => {
        copyBtn.textContent = "Copy";
      }, 1200);
    } catch {
      // Clipboard unavailable
    }
  });

  tableRefreshBtn.addEventListener("click", () => {
    switchTab(activeTab);
  });

  for (const btn of tabBtns) {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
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
      // ===== Handshake Lab Animation & Real Probe =====
  const HS_STEPS = [
    { client: "SYN_SENT", server: "SYN_RECEIVED", text: "1. Client calls connect() and sends SYN (seq=x) to the server's listening port." },
    { client: "SYN_SENT", server: "SYN_RECEIVED", text: "2. Server replies SYN-ACK (seq=y, ack=x+1), acknowledging the client's SYN." },
    { client: "ESTABLISHED", server: "ESTABLISHED", text: "3. Client sends ACK (ack=y+1). The 3-way handshake is complete (ESTABLISHED)." },
    { client: "ESTABLISHED", server: "ESTABLISHED", text: "4. Both sides exchange UTF-8 JSON chat messages over the TCP stream." },
    { client: "FIN_WAIT", server: "CLOSE_WAIT", text: "5. Client closes its socket and sends FIN to start teardown." },
    { client: "FIN_WAIT", server: "LAST_ACK", text: "6. Server acknowledges the client's FIN with ACK." },
    { client: "TIME_WAIT", server: "LAST_ACK", text: "7. Server closes its socket and sends its own FIN." },
    { client: "CLOSED (TIME_WAIT)", server: "CLOSED", text: "8. Client sends final ACK and enters TIME_WAIT before returning to CLOSED." },
  ];

  let hsIndex = -1;
  let hsTimer = null;

  function renderHsStep(idx) {
    hsIndex = idx;
    const rows = document.querySelectorAll(".hs-step");
    rows.forEach((el, i) => el.classList.toggle("active", i === idx));
    if (idx < 0) {
      hsClientStateEl.textContent = "CLOSED";
      hsServerStateEl.textContent = "LISTEN";
      hsExplainEl.textContent = "Press Play or Step to walk through the TCP handshake.";
      return;
    }
    const step = HS_STEPS[idx];
    hsClientStateEl.textContent = step.client;
    hsServerStateEl.textContent = step.server;
    hsExplainEl.textContent = step.text;
  }

  function stopHsPlay() {
    if (hsTimer) {
      clearInterval(hsTimer);
      hsTimer = null;
    }
  }

  hsPlayBtn.addEventListener("click", () => {
    stopHsPlay();
    if (hsIndex >= HS_STEPS.length - 1) renderHsStep(-1);
    hsTimer = setInterval(() => {
      if (hsIndex >= HS_STEPS.length - 1) {
        stopHsPlay();
        return;
      }
      renderHsStep(hsIndex + 1);
    }, 900);
  });

  hsPauseBtn.addEventListener("click", stopHsPlay);

  hsStepBtn.addEventListener("click", () => {
    stopHsPlay();
    renderHsStep((hsIndex + 1) % HS_STEPS.length);
  });

  hsResetBtn.addEventListener("click", () => {
    stopHsPlay();
    renderHsStep(-1);
  });

  function renderBarChart(container, values, unit) {
    container.replaceChildren();
    const maxVal = Math.max(...values, 0.01);
    values.forEach((val, idx) => {
      const row = document.createElement("div");
      row.className = "bar-row";

      const lbl = document.createElement("span");
      lbl.className = "bar-label mono";
      lbl.textContent = `#${idx + 1}`;

      const track = document.createElement("div");
      track.className = "bar-track";
      const fill = document.createElement("div");
      fill.className = "bar-fill";
      fill.style.width = `${Math.max(4, Math.round((val / maxVal) * 100))}%`;
      track.appendChild(fill);

      const valSpan = document.createElement("span");
      valSpan.className = "bar-val mono";
      valSpan.textContent = `${val.toFixed(2)} ${unit}`;

      row.appendChild(lbl);
      row.appendChild(track);
      row.appendChild(valSpan);
      container.appendChild(row);
    });
  }

  hsProbeBtn.addEventListener("click", async () => {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) return;
    const res = await fetch("/api/lab/handshake?runs=5", {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (res.status === 401) {
      showLogin("Session expired. Please log in again.");
      return;
    }
    const data = await res.json();
    hsRttBadgeEl.textContent = `${data.avg_ms} ms`;
    hsRttBadgeEl.hidden = false;
    hsProbeResultsEl.hidden = false;
    hsProbeSummaryEl.textContent = `Min: ${data.min_ms} ms | Avg: ${data.avg_ms} ms | Max: ${data.max_ms} ms`;
    renderBarChart(
      hsProbeChartEl,
      (data.runs || []).map((r) => r.connect_ms),
      "ms"
    );
  });

  // ===== WebSocket Upgrade Inspector & HTTP vs WS Experiment =====
  async function loadWsUpgrades() {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) return;
    const res = await fetch("/api/lab/ws-upgrades", {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (res.status === 401) {
      showLogin("Session expired. Please log in again.");
      return;
    }
    const list = await res.json();
    if (!Array.isArray(list) || list.length === 0) {
      wsReqPreEl.textContent = "No /ws upgrades recorded yet. Open Chat (/) in another tab to record one.";
      wsResPreEl.textContent = "—";
      wsAcceptFormulaEl.textContent = "";
      return;
    }
    const latest = list[0];
    const reqLines = [`GET ${latest.path} HTTP/1.1`];
    for (const [k, v] of Object.entries(latest.headers || {})) {
      reqLines.push(`${k}: ${v}`);
    }
    wsReqPreEl.textContent = reqLines.join("\n");

    const resLines = [
      `HTTP/1.1 ${latest.status}`,
      "Upgrade: websocket",
      "Connection: Upgrade",
      `Sec-WebSocket-Accept: ${latest.sec_websocket_accept || "—"}`,
    ];
    wsResPreEl.textContent = resLines.join("\n");
    wsAcceptFormulaEl.textContent =
      `Derived: base64(SHA-1("${latest.sec_websocket_key}" + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11")) = ${latest.sec_websocket_accept}`;
  }

  wsRefreshBtn.addEventListener("click", loadWsUpgrades);

  function waitWsPong() {
    return new Promise((resolve) => {
      pendingWsPongResolve = resolve;
    });
  }

  wsExpBtn.addEventListener("click", async () => {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    wsExpBtn.disabled = true;

    const httpTimes = [];
    for (let i = 0; i < 10; i++) {
      const t0 = performance.now();
      await fetch("/health", { cache: "no-store" });
      httpTimes.push(performance.now() - t0);
    }

    const wsTimes = [];
    for (let i = 0; i < 10; i++) {
      const t0 = performance.now();
      const p = waitWsPong();
      ws.send(JSON.stringify({ type: "ping", id: i }));
      await p;
      wsTimes.push(performance.now() - t0);
    }

    const httpAvg = httpTimes.reduce((a, b) => a + b, 0) / httpTimes.length;
    const wsAvg = wsTimes.reduce((a, b) => a + b, 0) / wsTimes.length;

    wsExpResultsEl.hidden = false;
    expHttpAvgEl.textContent = `HTTP fetch(/health) avg: ${httpAvg.toFixed(2)} ms`;
    expWsAvgEl.textContent = `WebSocket ping/pong avg: ${wsAvg.toFixed(2)} ms`;
    renderBarChart(expHttpChartEl, httpTimes, "ms");
    renderBarChart(expWsChartEl, wsTimes, "ms");
    wsExpBtn.disabled = false;
  });

  // ===== Backlog Lab Visual & WebSocket =====
  blBacklogSlider.addEventListener("input", () => {
    blBacklogValEl.textContent = blBacklogSlider.value;
  });
  blClientsSlider.addEventListener("input", () => {
    blClientsValEl.textContent = blClientsSlider.value;
  });

  function setupBacklogVisual(backlog, clients) {
    blSlotsLabelEl.textContent = `${backlog} slots (+1 OS margin)`;
    blSlotsEl.replaceChildren();
    for (let i = 0; i < backlog + 1; i++) {
      const slot = document.createElement("div");
      slot.className = "bl-slot" + (i === backlog ? " bl-slot-extra" : "");
      slot.textContent = i === backlog ? "+1" : String(i + 1);
      blSlotsEl.appendChild(slot);
    }

    blDotsEl.replaceChildren();
    for (let i = 1; i <= clients; i++) {
      const dot = document.createElement("span");
      dot.className = "bl-dot dot-waiting";
      dot.id = `bl-dot-${i}`;
      dot.textContent = String(i);
      blDotsEl.appendChild(dot);
    }
    blTbodyEl.replaceChildren();
    blSummaryEl.hidden = true;
  }

  function handleBacklogEvent(ev) {
    if (ev.type === "start") {
      setupBacklogVisual(ev.backlog, ev.clients);
      return;
    }
    if (ev.type === "client") {
      const dot = document.getElementById(`bl-dot-${ev.index}`);
      if (dot) {
        dot.className =
          "bl-dot " + (ev.result === "connected" ? "dot-ok" : "dot-drop");
      }
      if (ev.result === "connected") {
        const freeSlot = Array.from(blSlotsEl.children).find(
          (s) => !s.classList.contains("filled")
        );
        if (freeSlot) freeSlot.classList.add("filled");
      }

      const tr = document.createElement("tr");
      const td1 = document.createElement("td");
      td1.className = "mono";
      td1.textContent = String(ev.index);
      const td2 = document.createElement("td");
      td2.className = "mono";
      td2.textContent = ev.result;
      const td3 = document.createElement("td");
      td3.className = "mono";
      td3.textContent = String(ev.ms);
      tr.appendChild(td1);
      tr.appendChild(td2);
      tr.appendChild(td3);
      blTbodyEl.appendChild(tr);
      return;
    }
    if (ev.type === "accept") {
      const filledSlot = blSlotsEl.querySelector(".bl-slot.filled");
      if (filledSlot) filledSlot.classList.remove("filled");
      return;
    }
    if (ev.type === "summary") {
      blSummaryEl.textContent = `${ev.queued} queued, ${ev.dropped} dropped on ${ev.os}`;
      blSummaryEl.hidden = false;
      blRunBtn.disabled = false;
    }
  }

  function connectBacklogWs() {
    if (labWs && (labWs.readyState === WebSocket.OPEN || labWs.readyState === WebSocket.CONNECTING)) {
      return;
    }
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) return;
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    labWs = new WebSocket(`${protocol}//${window.location.host}/ws/lab?token=${encodeURIComponent(token)}`);
    labWs.addEventListener("message", (msg) => {
      try {
        handleBacklogEvent(JSON.parse(msg.data));
      } catch {
        // Ignore malformed
      }
    });
  }

  blRunBtn.addEventListener("click", async () => {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) return;
    blErrorEl.hidden = true;
    blRunBtn.disabled = true;
    connectBacklogWs();

    const backlog = Number(blBacklogSlider.value);
    const clients = Number(blClientsSlider.value);
    const mode = blModeSelect.value;

    const res = await fetch("/api/lab/backlog", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${token}`,
      },
      body: JSON.stringify({ backlog, clients, mode }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      blErrorEl.textContent = err.detail || `Error (${res.status})`;
      blErrorEl.hidden = false;
      blRunBtn.disabled = false;
    }
  });

  initAppShell();
  startLab();
    } catch {
      showLogin("Could not reach server.");
    }
  });

  async function startLab() {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) {
      showLogin();
      return;
    }
    loginGateEl.hidden = true;
    mainEl.hidden = false;
    const initialTab = window.location.hash === "#frame" ? "frame" : "interfaces";
    switchTab(initialTab);
    connectWs();
  }

  // ===== Handshake Lab Animation & Real Probe =====
  const HS_STEPS = [
    { client: "SYN_SENT", server: "SYN_RECEIVED", text: "1. Client calls connect() and sends SYN (seq=x) to the server's listening port." },
    { client: "SYN_SENT", server: "SYN_RECEIVED", text: "2. Server replies SYN-ACK (seq=y, ack=x+1), acknowledging the client's SYN." },
    { client: "ESTABLISHED", server: "ESTABLISHED", text: "3. Client sends ACK (ack=y+1). The 3-way handshake is complete (ESTABLISHED)." },
    { client: "ESTABLISHED", server: "ESTABLISHED", text: "4. Both sides exchange UTF-8 JSON chat messages over the TCP stream." },
    { client: "FIN_WAIT", server: "CLOSE_WAIT", text: "5. Client closes its socket and sends FIN to start teardown." },
    { client: "FIN_WAIT", server: "LAST_ACK", text: "6. Server acknowledges the client's FIN with ACK." },
    { client: "TIME_WAIT", server: "LAST_ACK", text: "7. Server closes its socket and sends its own FIN." },
    { client: "CLOSED (TIME_WAIT)", server: "CLOSED", text: "8. Client sends final ACK and enters TIME_WAIT before returning to CLOSED." },
  ];

  let hsIndex = -1;
  let hsTimer = null;

  function renderHsStep(idx) {
    hsIndex = idx;
    const rows = document.querySelectorAll(".hs-step");
    rows.forEach((el, i) => el.classList.toggle("active", i === idx));
    if (idx < 0) {
      hsClientStateEl.textContent = "CLOSED";
      hsServerStateEl.textContent = "LISTEN";
      hsExplainEl.textContent = "Press Play or Step to walk through the TCP handshake.";
      return;
    }
    const step = HS_STEPS[idx];
    hsClientStateEl.textContent = step.client;
    hsServerStateEl.textContent = step.server;
    hsExplainEl.textContent = step.text;
  }

  function stopHsPlay() {
    if (hsTimer) {
      clearInterval(hsTimer);
      hsTimer = null;
    }
  }

  hsPlayBtn.addEventListener("click", () => {
    stopHsPlay();
    if (hsIndex >= HS_STEPS.length - 1) renderHsStep(-1);
    hsTimer = setInterval(() => {
      if (hsIndex >= HS_STEPS.length - 1) {
        stopHsPlay();
        return;
      }
      renderHsStep(hsIndex + 1);
    }, 900);
  });

  hsPauseBtn.addEventListener("click", stopHsPlay);

  hsStepBtn.addEventListener("click", () => {
    stopHsPlay();
    renderHsStep((hsIndex + 1) % HS_STEPS.length);
  });

  hsResetBtn.addEventListener("click", () => {
    stopHsPlay();
    renderHsStep(-1);
  });

  function renderBarChart(container, values, unit) {
    container.replaceChildren();
    const maxVal = Math.max(...values, 0.01);
    values.forEach((val, idx) => {
      const row = document.createElement("div");
      row.className = "bar-row";

      const lbl = document.createElement("span");
      lbl.className = "bar-label mono";
      lbl.textContent = `#${idx + 1}`;

      const track = document.createElement("div");
      track.className = "bar-track";
      const fill = document.createElement("div");
      fill.className = "bar-fill";
      fill.style.width = `${Math.max(4, Math.round((val / maxVal) * 100))}%`;
      track.appendChild(fill);

      const valSpan = document.createElement("span");
      valSpan.className = "bar-val mono";
      valSpan.textContent = `${val.toFixed(2)} ${unit}`;

      row.appendChild(lbl);
      row.appendChild(track);
      row.appendChild(valSpan);
      container.appendChild(row);
    });
  }

  hsProbeBtn.addEventListener("click", async () => {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) return;
    const res = await fetch("/api/lab/handshake?runs=5", {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (res.status === 401) {
      showLogin("Session expired. Please log in again.");
      return;
    }
    const data = await res.json();
    hsRttBadgeEl.textContent = `${data.avg_ms} ms`;
    hsRttBadgeEl.hidden = false;
    hsProbeResultsEl.hidden = false;
    hsProbeSummaryEl.textContent = `Min: ${data.min_ms} ms | Avg: ${data.avg_ms} ms | Max: ${data.max_ms} ms`;
    renderBarChart(
      hsProbeChartEl,
      (data.runs || []).map((r) => r.connect_ms),
      "ms"
    );
  });

  // ===== WebSocket Upgrade Inspector & HTTP vs WS Experiment =====
  async function loadWsUpgrades() {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) return;
    const res = await fetch("/api/lab/ws-upgrades", {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (res.status === 401) {
      showLogin("Session expired. Please log in again.");
      return;
    }
    const list = await res.json();
    if (!Array.isArray(list) || list.length === 0) {
      wsReqPreEl.textContent = "No /ws upgrades recorded yet. Open Chat (/) in another tab to record one.";
      wsResPreEl.textContent = "—";
      wsAcceptFormulaEl.textContent = "";
      return;
    }
    const latest = list[0];
    const reqLines = [`GET ${latest.path} HTTP/1.1`];
    for (const [k, v] of Object.entries(latest.headers || {})) {
      reqLines.push(`${k}: ${v}`);
    }
    wsReqPreEl.textContent = reqLines.join("\n");

    const resLines = [
      `HTTP/1.1 ${latest.status}`,
      "Upgrade: websocket",
      "Connection: Upgrade",
      `Sec-WebSocket-Accept: ${latest.sec_websocket_accept || "—"}`,
    ];
    wsResPreEl.textContent = resLines.join("\n");
    wsAcceptFormulaEl.textContent =
      `Derived: base64(SHA-1("${latest.sec_websocket_key}" + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11")) = ${latest.sec_websocket_accept}`;
  }

  wsRefreshBtn.addEventListener("click", loadWsUpgrades);

  function waitWsPong() {
    return new Promise((resolve) => {
      pendingWsPongResolve = resolve;
    });
  }

  wsExpBtn.addEventListener("click", async () => {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    wsExpBtn.disabled = true;

    const httpTimes = [];
    for (let i = 0; i < 10; i++) {
      const t0 = performance.now();
      await fetch("/health", { cache: "no-store" });
      httpTimes.push(performance.now() - t0);
    }

    const wsTimes = [];
    for (let i = 0; i < 10; i++) {
      const t0 = performance.now();
      const p = waitWsPong();
      ws.send(JSON.stringify({ type: "ping", id: i }));
      await p;
      wsTimes.push(performance.now() - t0);
    }

    const httpAvg = httpTimes.reduce((a, b) => a + b, 0) / httpTimes.length;
    const wsAvg = wsTimes.reduce((a, b) => a + b, 0) / wsTimes.length;

    wsExpResultsEl.hidden = false;
    expHttpAvgEl.textContent = `HTTP fetch(/health) avg: ${httpAvg.toFixed(2)} ms`;
    expWsAvgEl.textContent = `WebSocket ping/pong avg: ${wsAvg.toFixed(2)} ms`;
    renderBarChart(expHttpChartEl, httpTimes, "ms");
    renderBarChart(expWsChartEl, wsTimes, "ms");
    wsExpBtn.disabled = false;
  });

  // ===== Backlog Lab Visual & WebSocket =====
  blBacklogSlider.addEventListener("input", () => {
    blBacklogValEl.textContent = blBacklogSlider.value;
  });
  blClientsSlider.addEventListener("input", () => {
    blClientsValEl.textContent = blClientsSlider.value;
  });

  function setupBacklogVisual(backlog, clients) {
    blSlotsLabelEl.textContent = `${backlog} slots (+1 OS margin)`;
    blSlotsEl.replaceChildren();
    for (let i = 0; i < backlog + 1; i++) {
      const slot = document.createElement("div");
      slot.className = "bl-slot" + (i === backlog ? " bl-slot-extra" : "");
      slot.textContent = i === backlog ? "+1" : String(i + 1);
      blSlotsEl.appendChild(slot);
    }

    blDotsEl.replaceChildren();
    for (let i = 1; i <= clients; i++) {
      const dot = document.createElement("span");
      dot.className = "bl-dot dot-waiting";
      dot.id = `bl-dot-${i}`;
      dot.textContent = String(i);
      blDotsEl.appendChild(dot);
    }
    blTbodyEl.replaceChildren();
    blSummaryEl.hidden = true;
  }

  function handleBacklogEvent(ev) {
    if (ev.type === "start") {
      setupBacklogVisual(ev.backlog, ev.clients);
      return;
    }
    if (ev.type === "client") {
      const dot = document.getElementById(`bl-dot-${ev.index}`);
      if (dot) {
        dot.className =
          "bl-dot " + (ev.result === "connected" ? "dot-ok" : "dot-drop");
      }
      if (ev.result === "connected") {
        const freeSlot = Array.from(blSlotsEl.children).find(
          (s) => !s.classList.contains("filled")
        );
        if (freeSlot) freeSlot.classList.add("filled");
      }

      const tr = document.createElement("tr");
      const td1 = document.createElement("td");
      td1.className = "mono";
      td1.textContent = String(ev.index);
      const td2 = document.createElement("td");
      td2.className = "mono";
      td2.textContent = ev.result;
      const td3 = document.createElement("td");
      td3.className = "mono";
      td3.textContent = String(ev.ms);
      tr.appendChild(td1);
      tr.appendChild(td2);
      tr.appendChild(td3);
      blTbodyEl.appendChild(tr);
      return;
    }
    if (ev.type === "accept") {
      const filledSlot = blSlotsEl.querySelector(".bl-slot.filled");
      if (filledSlot) filledSlot.classList.remove("filled");
      return;
    }
    if (ev.type === "summary") {
      blSummaryEl.textContent = `${ev.queued} queued, ${ev.dropped} dropped on ${ev.os}`;
      blSummaryEl.hidden = false;
      blRunBtn.disabled = false;
    }
  }

  function connectBacklogWs() {
    if (labWs && (labWs.readyState === WebSocket.OPEN || labWs.readyState === WebSocket.CONNECTING)) {
      return;
    }
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) return;
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    labWs = new WebSocket(`${protocol}//${window.location.host}/ws/lab?token=${encodeURIComponent(token)}`);
    labWs.addEventListener("message", (msg) => {
      try {
        handleBacklogEvent(JSON.parse(msg.data));
      } catch {
        // Ignore malformed
      }
    });
  }

  blRunBtn.addEventListener("click", async () => {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) return;
    blErrorEl.hidden = true;
    blRunBtn.disabled = true;
    connectBacklogWs();

    const backlog = Number(blBacklogSlider.value);
    const clients = Number(blClientsSlider.value);
    const mode = blModeSelect.value;

    const res = await fetch("/api/lab/backlog", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${token}`,
      },
      body: JSON.stringify({ backlog, clients, mode }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      blErrorEl.textContent = err.detail || `Error (${res.status})`;
      blErrorEl.hidden = false;
      blRunBtn.disabled = false;
    }
  });

  // ===== Ethernet Frame Viewer =====
  const FRAME_EXPLAINS = {
    wired: {
      preamble: "7-byte alternating 1/0 pattern + 1-byte SFD used by Ethernet NICs to synchronize clock timing.",
      dst_mac: "Destination 48-bit MAC address on the local Ethernet LAN (or the default gateway router's MAC).",
      src_mac: "Source 48-bit MAC address of the server's active Ethernet NIC.",
      ethertype: "0x0800 tells the receiving NIC that the frame payload is an IPv4 packet.",
      ip_ver: "IP version 4 (4-bit header field).",
      ttl: "Time To Live decremented by each router hop to prevent routing loops (kernel-managed; see Wireshark).",
      proto: "Protocol 6 identifies the IP payload as a TCP segment.",
      src_ip: "Source IPv4 address of the NetChat server.",
      dst_ip: "Destination IPv4 address of the selected chat client.",
      src_port: "Source TCP port on the server (8000 for WebSocket, 55555 for raw TCP).",
      dst_port: "Destination ephemeral TCP port assigned by the client's OS.",
      seq: "32-bit TCP sequence number tracking byte order in the stream (kernel-managed; see Wireshark).",
      ack: "32-bit TCP acknowledgment number confirming received bytes (kernel-managed; see Wireshark).",
      flags: "TCP control flags such as PSH (push data to app) and ACK (see Wireshark).",
      payload: "Application-layer UTF-8 JSON chat message carried inside the TCP stream.",
      fcs: "4-byte Ethernet Frame Check Sequence (CRC-32) verified in hardware by the NIC (see Wireshark).",
    },
    wifi: {
      preamble: "802.11 PLCP preamble and physical-layer header synchronize the Wi-Fi radio receiver before MAC bits.",
      dst_mac: "802.11 Receiver/Destination MAC address (typically the Wi-Fi Access Point BSSID or LAN device).",
      src_mac: "802.11 Transmitter/Source MAC address of the server's wireless adapter.",
      ethertype: "SNAP/LLC header carries EtherType 0x0800 so the OS knows the payload is IPv4.",
      ip_ver: "IP version 4 (4-bit header field).",
      ttl: "Time To Live decremented by each router hop (kernel-managed; see Wireshark).",
      proto: "Protocol 6 identifies the IP payload as a TCP segment.",
      src_ip: "Source IPv4 address of the NetChat server.",
      dst_ip: "Destination IPv4 address of the selected chat client.",
      src_port: "Source TCP port on the server (8000 for WebSocket, 55555 for raw TCP).",
      dst_port: "Destination ephemeral TCP port on the client.",
      seq: "32-bit TCP sequence number for reliable in-order delivery over Wi-Fi (see Wireshark).",
      ack: "32-bit TCP acknowledgment number (see Wireshark).",
      flags: "TCP control flags (PSH, ACK) inside the encrypted 802.11 WPA2/WPA3 frame (see Wireshark).",
      payload: "Application-layer UTF-8 JSON chat message carried inside the TCP stream.",
      fcs: "4-byte 802.11 Frame Check Sequence (CRC-32) used to detect wireless bit errors (see Wireshark).",
    },
  };

  async function loadFrameInfo() {
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) return;
    const [infoRes, statsRes] = await Promise.all([
      fetch("/api/lab/frame-info", { headers: { Authorization: `Bearer ${token}` } }),
      fetch("/api/stats", { headers: { Authorization: `Bearer ${token}` } }),
    ]);
    if (infoRes.status === 401 || statsRes.status === 401) {
      showLogin("Session expired. Please log in again.");
      return;
    }
    const info = await infoRes.json();
    const stats = await statsRes.json();

    if (info.interface) {
      fvSrcMacEl.textContent = info.interface.mac || "—";
      fvSrcIpEl.textContent = info.interface.ipv4 || "—";
    }
    fvSrcPortEl.textContent = String(info.web_port || 8000);
    frameArpNoteEl.textContent = info.default_gateway
      ? `Default gateway: ${info.default_gateway}`
      : "Default gateway: unavailable";

    frameClients = stats.connections || [];
    const prev = frameClientSelect.value;
    frameClientSelect.replaceChildren();
    const defOpt = document.createElement("option");
    defOpt.value = "";
    defOpt.textContent = "Select connected client...";
    frameClientSelect.appendChild(defOpt);
    for (const c of frameClients) {
      const opt = document.createElement("option");
      opt.value = c.addr;
      opt.textContent = `${c.nickname} (${c.kind}, ${c.addr})`;
      frameClientSelect.appendChild(opt);
    }
    if (prev) frameClientSelect.value = prev;
  }

  frameClientSelect.addEventListener("change", () => {
    const addr = frameClientSelect.value;
    if (!addr) {
      fvDstIpEl.textContent = "—";
      fvDstPortEl.textContent = "?";
      fvDstMacEl.textContent = "?";
      return;
    }
    const parts = addr.split(":");
    fvDstIpEl.textContent = parts[0] || "—";
    fvDstPortEl.textContent = parts[1] || "?";
    const match = frameClients.find((c) => c.addr === addr);
    if (match) {
      fvSrcPortEl.textContent = match.kind === "tcp" ? "55555" : "8000";
    }
    fvDstMacEl.textContent = "?";
  });

  frameArpBtn.addEventListener("click", async () => {
    const ip = fvDstIpEl.textContent.trim();
    if (!ip || ip === "—") {
      frameArpNoteEl.textContent = "Select a connected client first.";
      return;
    }
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (!token) return;
    const res = await fetch(`/api/lab/arp-lookup?ip=${encodeURIComponent(ip)}`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    const data = await res.json();
    if (res.ok && data.found && data.mac) {
      fvDstMacEl.textContent = data.mac;
      frameArpNoteEl.textContent = `ARP hit: ${data.ip} -> ${data.mac}`;
    } else {
      fvDstMacEl.textContent = "? (not in ARP)";
      frameArpNoteEl.textContent = `No ARP entry for ${ip} (off-LAN or loopback).`;
    }
  });

  frameMediaToggle.addEventListener("click", () => {
    frameMedia = frameMedia === "wired" ? "wifi" : "wired";
    frameMediaToggle.textContent =
      frameMedia === "wired" ? "Wired (Ethernet)" : "Wi-Fi";
  });

  for (const fieldEl of document.querySelectorAll(".frame-field")) {
    const showExplain = () => {
      const key = fieldEl.dataset.field;
      frameExplainEl.textContent =
        (FRAME_EXPLAINS[frameMedia] && FRAME_EXPLAINS[frameMedia][key]) || "";
    };
    fieldEl.addEventListener("mouseenter", showExplain);
    fieldEl.addEventListener("focus", showExplain);
  }

  initAppShell();
  startLab();
})();
