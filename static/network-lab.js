(() => {
  const TOKEN_KEY = "netchat_admin_token";

  const loginGateEl = document.getElementById("lab-login");
  const mainEl = document.getElementById("lab-main");
  const loginFormEl = document.getElementById("lab-login-form");
  const passwordEl = document.getElementById("lab-password");
  const loginErrorEl = document.getElementById("lab-login-error");

  const wsStatusEl = document.getElementById("lab-ws-status");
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
  };

  let activeTab = "interfaces";
  let ws = null;
  let running = false;
  let currentLines = [];

  function setWsStatus(connected) {
    wsStatusEl.textContent = connected ? "Connected" : "Reconnecting...";
    wsStatusEl.className =
      "ws-badge " + (connected ? "ws-connected" : "ws-reconnecting");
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
      btn.classList.toggle("active", btn.dataset.tab === tabName);
    }
    howToReadEl.textContent = HOW_TO_READ[tabName] || "";
    toolErrorEl.hidden = true;

    if (tabName === "interfaces" || tabName === "ports") {
      tablePanelEl.hidden = false;
      termPanelEl.hidden = true;
      tableTitleEl.textContent =
        tabName === "interfaces" ? "Network Interfaces" : "Listening Ports (LISTEN)";
      if (tabName === "interfaces") loadInterfaces();
      else loadPorts();
    } else {
      tablePanelEl.hidden = true;
      termPanelEl.hidden = false;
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
    switchTab("interfaces");
    connectWs();
  }

  startLab();
})();
