(() => {
  const joinScreen = document.getElementById("join-screen");
  const chatScreen = document.getElementById("chat-screen");
  const joinForm = document.getElementById("join-form");
  const nicknameInput = document.getElementById("nickname-input");
  const joinError = document.getElementById("join-error");

  const roomTitle = document.getElementById("room-title");
  const adminBadge = document.getElementById("admin-badge");
  const meLabel = document.getElementById("me-label");
  const wsStatusEl = document.getElementById("chat-ws-status");
  const sidebarToggle = document.getElementById("sidebar-toggle");
  const chatSidebar = document.getElementById("chat-sidebar");

  const roomForm = document.getElementById("room-form");
  const roomInput = document.getElementById("room-input");
  const roomListEl = document.getElementById("room-list");
  const userListEl = document.getElementById("user-list");
  const onlineCountEl = document.getElementById("online-count");

  const messagesEl = document.getElementById("messages");
  const typingIndicatorEl = document.getElementById("typing-indicator");
  const messageForm = document.getElementById("message-form");
  const messageInput = document.getElementById("message-input");
  const charCounterEl = document.getElementById("char-counter");
  const sendBtn = messageForm.querySelector('button[type="submit"]');

  const encLockEl = document.getElementById("enc-lock");
  const encToggleEl = document.getElementById("enc-toggle");
  const encNoteEl = document.getElementById("enc-note");
  const demoToggleEl = document.getElementById("demo-toggle");
  const demoControlsEl = document.getElementById("demo-controls");
  const demoCorruptBtn = document.getElementById("demo-corrupt-btn");
  const demoSpamBtn = document.getElementById("demo-spam-btn");
  const corruptChunkToggleEl = document.getElementById("corrupt-chunk-toggle");
  const fileInputEl = document.getElementById("file-input");
  const sendFileBtn = document.getElementById("send-file-btn");
  const fileProgressWrapEl = document.getElementById("file-progress-wrap");
  const fileProgressEl = document.getElementById("file-progress");
  const fileStatusEl = document.getElementById("file-status");
  const chatLayoutEl = document.querySelector(".chat-layout");
  const protocolToggleBtn = document.getElementById("protocol-toggle");
  const themeToggleBtn = document.getElementById("theme-toggle");
  const protocolPanelEl = document.getElementById("protocol-panel");
  const protocolLogEl = document.getElementById("protocol-log");
  const protocolClearBtn = document.getElementById("protocol-clear");

  const layerMapToggleBtn = document.getElementById("layer-map-toggle");
  const layerMapPanelEl = document.getElementById("layer-map-panel");
  const layerMapCloseBtn = document.getElementById("layer-map-close");
  const layerAppProtoEl = document.getElementById("layer-app-proto");
  const layerAppDataEl = document.getElementById("layer-app-data");
  const layerTransInfoEl = document.getElementById("layer-trans-info");
  const layerNetInfoEl = document.getElementById("layer-net-info");
  const layerNetTtlEl = document.getElementById("layer-net-ttl");
  const layerLinkInfoEl = document.getElementById("layer-link-info");

  const netServerEl = document.getElementById("net-server");
  const netEncEl = document.getElementById("net-enc");
  const netLatencyEl = document.getElementById("net-latency");

  const hasWebCrypto = Boolean(window.crypto && window.crypto.subtle);
  const utf8Enc = new TextEncoder();
  const utf8Dec = new TextDecoder();

  const CRC_TABLE = (() => {
    const tbl = new Uint32Array(256);
    for (let i = 0; i < 256; i++) {
      let c = i;
      for (let k = 0; k < 8; k++) {
        c = (c & 1) ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1);
      }
      tbl[i] = c >>> 0;
    }
    return tbl;
  })();

  function crc32Bytes(bytes) {
    let crc = 0xffffffff;
    for (let i = 0; i < bytes.length; i++) {
      crc = CRC_TABLE[(crc ^ bytes[i]) & 0xff] ^ (crc >>> 8);
    }
    return (crc ^ 0xffffffff) >>> 0;
  }

  function crc32(str) {
    return crc32Bytes(utf8Enc.encode(str));
  }

  let ws = null;
  let myNick = "";
  let currentRoom = "general";
  let joined = false;
  let isAdmin = false;
  let lastUsers = [];
  let inHistoryBatch = false;
  let aesKey = null;
  let encEnabled = false;
  let wantEncOnReconnect = false;
  let preventReconnect = false;
  let reconnectAttempt = 0;
  let reconnectTimer = null;
  let pingTimer = null;
  let pendingAckResolve = null;
  let layerInfo = null;
  let lastPingSentAt = null;
  let lastTypingSentAt = 0;
  const activeTypers = new Map();
  const knownRooms = new Set(["general"]);

  function logProtocol(direction, obj) {
    const row = document.createElement("div");
    row.className = "proto-entry " + (direction === "OUT" ? "proto-out" : "proto-in");

    const dirSpan = document.createElement("span");
    dirSpan.className = "proto-dir";
    dirSpan.textContent = direction;

    const jsonSpan = document.createElement("span");
    jsonSpan.className = "mono";
    jsonSpan.textContent = typeof obj === "string" ? obj : JSON.stringify(obj);

    row.appendChild(dirSpan);
    row.appendChild(jsonSpan);
    protocolLogEl.appendChild(row);
    while (protocolLogEl.children.length > 100) {
      protocolLogEl.removeChild(protocolLogEl.firstChild);
    }
    protocolLogEl.scrollTop = protocolLogEl.scrollHeight;
  }

  function sendWs(obj) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    const raw = JSON.stringify(obj);
    logProtocol("OUT", raw);
    ws.send(raw);
  }

  function b64ToBytes(b64) {
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) {
      bytes[i] = bin.charCodeAt(i);
    }
    return bytes;
  }

  function bytesToB64(bytes) {
    let bin = "";
    for (let i = 0; i < bytes.length; i++) {
      bin += String.fromCharCode(bytes[i]);
    }
    return btoa(bin);
  }

  function pemToSpkiBuffer(pem) {
    const clean = pem
      .replace("-----BEGIN PUBLIC KEY-----", "")
      .replace("-----END PUBLIC KEY-----", "")
      .replace(/\s+/g, "");
    return b64ToBytes(clean).buffer;
  }

  async function handleHelloKeyExchange(pubkeyPem) {
    function waitForAck(expectedSeq, timeoutMs = 2000) {
    return new Promise((resolve) => {
      const timer = setTimeout(() => {
        if (pendingAckResolve) {
          pendingAckResolve = null;
          resolve(null);
        }
      }, timeoutMs);
      pendingAckResolve = (ack) => {
        clearTimeout(timer);
        resolve(ack && ack.seq === expectedSeq ? ack : null);
      };
    });
  }

  async function computeSha256Hex(arrayBuf) {
    if (!hasWebCrypto) return "";
    const digest = await crypto.subtle.digest("SHA-256", arrayBuf);
    return Array.from(new Uint8Array(digest))
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("");
  }

  sendFileBtn.addEventListener("click", async () => {
    const file = fileInputEl.files && fileInputEl.files[0];
    if (!file || !ws || ws.readyState !== WebSocket.OPEN) return;

    const chunkSize = 8192;
    const buf = await file.arrayBuffer();
    const bytes = new Uint8Array(buf);
    const totalChunks = Math.max(1, Math.ceil(bytes.length / chunkSize));
    let ackCount = 0;
    let retries = 0;
    let corruptOnce = corruptChunkToggleEl.checked;

    fileProgressWrapEl.hidden = false;
    fileProgressEl.value = 0;
    fileProgressEl.max = totalChunks;
    let shaNote = "";
    const sha256 = await computeSha256Hex(buf);
    if (!sha256) {
      shaNote = " | SHA-256 skipped (needs HTTPS/localhost)";
    }

    const startAckPromise = waitForAck(-1, 2000);
    sendWs({
      type: "file_start",
      name: file.name,
      size: bytes.length,
      chunk_size: chunkSize,
    });
    const startAck = await startAckPromise;
    if (!startAck || !startAck.ok) {
      fileStatusEl.textContent = "Server rejected file transfer.";
      return;
    }

    for (let seq = 0; seq < totalChunks; seq++) {
      const slice = bytes.slice(seq * chunkSize, (seq + 1) * chunkSize);
      const realCrc = crc32Bytes(slice);
      const dataB64 = bytesToB64(slice);

      let sentOk = false;
      let crcStatus = "CRC OK";
      for (let attempt = 0; attempt < 4; attempt++) {
        let sendCrc = realCrc;
        if (corruptOnce && seq === 0) {
          sendCrc = (realCrc ^ 0xffffffff) >>> 0;
          corruptOnce = false;
          crcStatus = "CRC corrupted (retrying)";
        }

        const ackPromise = waitForAck(seq, 2000);
        sendWs({ type: "file_chunk", seq, data: dataB64, crc: sendCrc });
        const ack = await ackPromise;
        if (ack && ack.ok) {
          sentOk = true;
          ackCount += 1;
          crcStatus = "CRC OK";
          break;
        }
        retries += 1;
      }

      fileProgressEl.value = seq + 1;
      fileStatusEl.textContent = `chunk ${seq + 1}/${totalChunks}, ACK ${ackCount}, retries ${retries}, ${crcStatus}${shaNote}`;
      if (!sentOk) {
        fileStatusEl.textContent = `Transfer failed at chunk ${seq} after 3 retries.`;
        return;
      }
    }

    sendWs({ type: "file_end", sha256 });
    fileInputEl.value = "";
  });

  function applyTheme(theme) {
    const isLight = theme === "light";
    document.documentElement.setAttribute("data-theme", isLight ? "light" : "dark");
    themeToggleBtn.textContent = isLight ? "Dark Mode" : "Light Mode";
    try {
      localStorage.setItem("netchat_theme", isLight ? "light" : "dark");
    } catch {
      // Ignore storage errors in restricted contexts
    }
  }

  try {
    const savedTheme = localStorage.getItem("netchat_theme");
    if (savedTheme === "light" || savedTheme === "dark") {
      applyTheme(savedTheme);
    }
  } catch {
    // Ignore storage errors
  }

  themeToggleBtn.addEventListener("click", () => {
    const current = document.documentElement.getAttribute("data-theme");
    applyTheme(current === "light" ? "dark" : "light");
  });

  if (!hasWebCrypto) {
      encToggleEl.disabled = true;
      encNoteEl.textContent = "Encryption needs HTTPS or localhost";
      return;
    }
    try {
      const rsaPub = await crypto.subtle.importKey(
        "spki",
        pemToSpkiBuffer(pubkeyPem),
        { name: "RSA-OAEP", hash: "SHA-256" },
        false,
        ["encrypt"]
      );
      aesKey = await crypto.subtle.generateKey(
        { name: "AES-GCM", length: 256 },
        true,
        ["encrypt", "decrypt"]
      );
      const rawAes = await crypto.subtle.exportKey("raw", aesKey);
      const wrapped = await crypto.subtle.encrypt(
        { name: "RSA-OAEP" },
        rsaPub,
        rawAes
      );
      sendWs({ type: "key", enc_key: bytesToB64(new Uint8Array(wrapped)) });
    } catch {
      encToggleEl.disabled = true;
      encNoteEl.textContent = "Key exchange failed";
    }
  }

  async function encryptText(plaintext) {
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const ct = await crypto.subtle.encrypt(
      { name: "AES-GCM", iv },
      aesKey,
      utf8Enc.encode(plaintext)
    );
    const ctBytes = new Uint8Array(ct);
    const combined = new Uint8Array(iv.length + ctBytes.length);
    combined.set(iv, 0);
    combined.set(ctBytes, iv.length);
    return bytesToB64(combined);
  }

  async function decryptText(tokenB64) {
    const combined = b64ToBytes(tokenB64);
    const iv = combined.slice(0, 12);
    const ct = combined.slice(12);
    const plainBuf = await crypto.subtle.decrypt(
      { name: "AES-GCM", iv },
      aesKey,
      ct
    );
    return utf8Dec.decode(plainBuf);
  }

  function updateEncUi(on) {
    encEnabled = on;
    encToggleEl.checked = on;
    encLockEl.textContent = on ? "🔒" : "🔓";
    netEncEl.textContent = on ? "ON (AES-256-GCM)" : "OFF";
  }

  function showSidePanel(panelName) {
    protocolPanelEl.hidden = panelName !== "protocol";
    layerMapPanelEl.hidden = panelName !== "layer";
    chatLayoutEl.classList.toggle("with-protocol", panelName !== null);
  }

  function renderLayerMap(rawMsg) {
    showSidePanel("layer");
    const info = layerInfo || {
      server_ip: window.location.hostname || "127.0.0.1",
      web_port: window.location.port || "8000",
      tcp_port: 55555,
      client_ip: "127.0.0.1",
      client_port: "ephemeral",
      protocol_ws: "WebSocket frames over HTTP",
      ttl_note: "IPv4 packet with TTL (hop limit)",
      link_note: "MAC addresses are not visible to the app; see arp -a and Wireshark",
    };

    layerAppProtoEl.textContent = info.protocol_ws;
    layerAppDataEl.textContent = JSON.stringify(rawMsg);
    layerTransInfoEl.textContent = `TCP | src port ${info.client_port} -> dst port ${info.web_port} (TCP chat port: ${info.tcp_port})`;
    layerNetInfoEl.textContent = `IP | ${info.client_ip} -> ${info.server_ip}`;
    layerNetTtlEl.textContent = info.ttl_note;
    layerLinkInfoEl.textContent = info.link_note;
  }

  async function loadLayerInfo() {
    try {
      const res = await fetch("/api/layer-info");
      if (!res.ok) return;
      layerInfo = await res.json();
      netServerEl.textContent = `${layerInfo.server_ip}:${layerInfo.web_port}`;
    } catch {
      netServerEl.textContent = window.location.host;
    }
  }

  function setStatus(text, connected) {
    wsStatusEl.textContent = text;
    wsStatusEl.className =
      "ws-badge " + (connected ? "ws-connected" : "ws-reconnecting");
    sendBtn.disabled = !connected;
  }

  function renderTypingIndicator() {
    if (activeTypers.size === 0) {
      typingIndicatorEl.hidden = true;
      typingIndicatorEl.textContent = "";
      return;
    }
    const names = Array.from(activeTypers.keys());
    typingIndicatorEl.textContent =
      names.length === 1
        ? `${names[0]} is typing...`
        : `${names.join(", ")} are typing...`;
    typingIndicatorEl.hidden = false;
  }

  function showUserTyping(user) {
    if (!user || user === myNick) return;
    if (activeTypers.has(user)) {
      clearTimeout(activeTypers.get(user));
    }
    const timer = setTimeout(() => {
      activeTypers.delete(user);
      renderTypingIndicator();
    }, 3000);
    activeTypers.set(user, timer);
    renderTypingIndicator();
  }

  function formatTs(ts) {
    if (typeof ts === "number") {
      return new Date(ts * 1000).toLocaleTimeString();
    }
    return new Date().toLocaleTimeString();
  }

  function showJoinError(text) {
    joinError.textContent = text;
    joinError.hidden = false;
  }

  function renderRooms() {
    roomListEl.replaceChildren();
    for (const room of Array.from(knownRooms).sort()) {
      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "sidebar-item" + (room === currentRoom ? " active" : "");
      btn.textContent = `#${room}`;
      btn.addEventListener("click", () => {
        switchRoom(room);
      });
      li.appendChild(btn);
      roomListEl.appendChild(li);
    }
  }

  function renderUsers(users) {
    lastUsers = users;
    onlineCountEl.textContent = String(users.length);
    userListEl.replaceChildren();
    for (const user of users) {
      const li = document.createElement("li");
      li.className = "user-row";

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "sidebar-item";
      btn.textContent = user === myNick ? `${user} (you)` : user;
      btn.addEventListener("click", () => {
        messageInput.value = `/msg ${user} `;
        messageInput.focus();
        chatSidebar.classList.remove("open");
      });
      li.appendChild(btn);

      if (isAdmin && user !== myNick) {
        const kickBtn = document.createElement("button");
        kickBtn.type = "button";
        kickBtn.className = "btn-mini btn-warn";
        kickBtn.textContent = "Kick";
        kickBtn.addEventListener("click", () => {
          if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: "cmd", name: "kick", target: user }));
          }
        });

        const banBtn = document.createElement("button");
        banBtn.type = "button";
        banBtn.className = "btn-mini btn-danger";
        banBtn.textContent = "Ban";
        banBtn.addEventListener("click", () => {
          if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: "cmd", name: "ban", target: user }));
          }
        });

        li.appendChild(kickBtn);
        li.appendChild(banBtn);
      }

      userListEl.appendChild(li);
    }
  }

  function appendHistoryDivider(labelText) {
    const atBottom =
      messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 40;
    const div = document.createElement("div");
    div.className = "history-divider";
    div.textContent = labelText;
    messagesEl.appendChild(div);
    if (atBottom) {
      messagesEl.scrollTop = messagesEl.scrollHeight;
    }
  }

  function appendMessageRow({ kind, sender, text, ts, isPrivate, isAnnouncement, isHistory, fileUrl, fileName, rawMsg }) {
    const atBottom =
      messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 40;
    const row = document.createElement("div");
    if (kind === "system") {
      row.className = "msg-row msg-system";
      row.textContent = text;
    } else if (kind === "error") {
      row.className = "msg-row msg-error";
      row.textContent = text;
    } else if (isAnnouncement) {
      row.className = "msg-row msg-announcement";
      const label = document.createElement("div");
      label.className = "msg-meta";
      label.textContent = `ANNOUNCEMENT (${formatTs(ts)})`;
      const body = document.createElement("div");
      body.className = "msg-text";
      body.textContent = text;
      row.appendChild(label);
      row.appendChild(body);
    } else {
      const isOwn = sender === myNick;
      row.className =
        "msg-row " +
        (isOwn ? "msg-own" : "msg-other") +
        (isPrivate ? " msg-private" : "") +
        (isHistory ? " msg-history" : "");

      const meta = document.createElement("div");
      meta.className = "msg-meta";

      const senderSpan = document.createElement("span");
      senderSpan.className = "msg-sender";
      senderSpan.textContent = isPrivate ? `${sender} (private)` : sender;

      const timeSpan = document.createElement("span");
      timeSpan.textContent = formatTs(ts);

      meta.appendChild(senderSpan);
      meta.appendChild(timeSpan);

      if (rawMsg) {
        const traceBtn = document.createElement("button");
        traceBtn.type = "button";
        traceBtn.className = "btn-mini trace-btn";
        traceBtn.textContent = "Trace";
        traceBtn.addEventListener("click", () => renderLayerMap(rawMsg));
        meta.appendChild(traceBtn);
      }

      const body = document.createElement("div");
      body.className = "msg-text";
      body.textContent = text;

      row.appendChild(meta);
      row.appendChild(body);

      if (typeof fileUrl === "string" && fileUrl.startsWith("/files/")) {
        const link = document.createElement("a");
        link.className = "file-download-link";
        link.href = fileUrl;
        link.download = fileName || "download";
        link.textContent = `Download ${fileName || "file"}`;
        row.appendChild(link);
      }
    }

    messagesEl.appendChild(row);
    if (atBottom || sender === myNick) {
      messagesEl.scrollTop = messagesEl.scrollHeight;
    }
  }

  function switchRoom(roomName) {
    const clean = roomName.trim();
    if (!clean || !ws || ws.readyState !== WebSocket.OPEN) return;
    knownRooms.add(clean);
    sendWs({ type: "join", room: clean });
    chatSidebar.classList.remove("open");
  }

  async function handleServerMessage(msg) {
    if (msg.type === "ping") {
      sendWs({ type: "pong", id: msg.id });
      return;
    }

    if (msg.type === "pong") {
      if (lastPingSentAt !== null) {
        netLatencyEl.textContent = `${Date.now() - lastPingSentAt} ms`;
        lastPingSentAt = null;
      }
      return;
    }

    if (msg.type === "hello" && typeof msg.pubkey === "string") {
      await handleHelloKeyExchange(msg.pubkey);
      return;
    }

    if (msg.type === "key") {
      if (msg.ok && hasWebCrypto) {
        encToggleEl.disabled = false;
        encNoteEl.textContent = "AES-256-GCM key ready";
        if (wantEncOnReconnect) {
          wantEncOnReconnect = false;
          sendWs({ type: "cmd", name: "encryption", target: "on" });
        }
      }
      return;
    }

    if (msg.type === "cmd" && msg.name === "typing") {
      if (!msg.target || msg.target === currentRoom) {
        showUserTyping(msg.user);
      }
      return;
    }

    if (msg.type === "file_ack") {
      if (pendingAckResolve) {
        const resolve = pendingAckResolve;
        pendingAckResolve = null;
        resolve(msg);
      }
      return;
    }

    if (msg.type === "error") {
      const errText = msg.text || "Error";
      if (
        errText.includes("kicked by admin") ||
        errText.includes("banned by admin") ||
        errText.includes("Invalid admin password")
      ) {
        preventReconnect = true;
      }
      if (!joined) {
        showJoinError(errText);
      } else {
        appendMessageRow({ kind: "error", text: errText });
      }
      return;
    }

    if (!joined && (msg.type === "join" || msg.type === "users")) {
      joined = true;
      joinScreen.hidden = true;
      chatScreen.hidden = false;
      meLabel.textContent = `Signed in as ${myNick}`;
      renderRooms();
      messageInput.focus();
      if (currentRoom !== "general") {
        sendWs({ type: "join", room: currentRoom });
      }
    }

    if (msg.type === "users") {
      if (msg.room) {
        currentRoom = msg.room;
        knownRooms.add(currentRoom);
        roomTitle.textContent = `#${currentRoom}`;
        renderRooms();
      }
      renderUsers(Array.isArray(msg.users) ? msg.users : []);
      return;
    }

    if (msg.type === "join") {
      if (msg.user === myNick && msg.room) {
        currentRoom = msg.room;
        knownRooms.add(currentRoom);
        roomTitle.textContent = `#${currentRoom}`;
        renderRooms();
      }
      appendMessageRow({
        kind: "system",
        text: `${msg.user} joined #${msg.room || currentRoom} (${formatTs(msg.ts)})`,
      });
      return;
    }

    if (msg.type === "leave") {
      appendMessageRow({
        kind: "system",
        text: `${msg.user} left #${msg.room || currentRoom} (${formatTs(msg.ts)})`,
      });
      return;
    }

    if (msg.type === "chat") {
      if (msg.admin === true) {
        isAdmin = true;
        adminBadge.hidden = false;
        renderUsers(lastUsers);
      }
      if (typeof msg.encryption === "boolean") {
        updateEncUi(msg.encryption);
      }
      let displayText = msg.text || "";
      if (msg.enc === true && aesKey) {
        try {
          displayText = await decryptText(displayText);
        } catch {
          displayText = "[decryption error]";
        }
      }
      if (typeof msg.crc === "number" && msg.crc !== crc32(displayText)) {
        appendMessageRow({
          kind: "error",
          text: `CRC32 mismatch on message from ${msg.from || "server"}`,
        });
      }
      if (msg.announcement === true) {
        appendMessageRow({
          kind: "chat",
          text: displayText,
          ts: msg.ts,
          isAnnouncement: true,
        });
        return;
      }
      const isHistory = Boolean(msg.history);
      if (isHistory && !inHistoryBatch) {
        inHistoryBatch = true;
        appendHistoryDivider("earlier messages");
      } else if (!isHistory && inHistoryBatch) {
        inHistoryBatch = false;
      }
      const sender = msg.from || "?";
      const label = msg.private && msg.to && sender === myNick
        ? `${sender} -> ${msg.to}`
        : sender;
      appendMessageRow({
        kind: "chat",
        sender: msg.enc ? `🔒 ${label}` : label,
        text: displayText,
        ts: msg.ts,
        isPrivate: Boolean(msg.private),
        isHistory,
        fileUrl: msg.file_url,
        fileName: msg.file_name,
        rawMsg: msg,
      });
    }
  }

  function connectAndJoin(nick, isReconnect = false) {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    if (pingTimer) {
      clearInterval(pingTimer);
      pingTimer = null;
    }
    if (ws) {
      ws.close();
    }
    myNick = nick;
    if (!isReconnect) {
      joined = false;
      preventReconnect = false;
      reconnectAttempt = 0;
      joinError.hidden = true;
    }
    aesKey = null;
    inHistoryBatch = false;

    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${protocol}//${window.location.host}/ws`;
    setStatus(isReconnect ? "Reconnecting..." : "Connecting...", false);
    ws = new WebSocket(url);

    ws.addEventListener("open", () => {
      reconnectAttempt = 0;
      setStatus("Connected", true);
      loadLayerInfo();
      sendWs({ type: "join", user: myNick });
      pingTimer = setInterval(() => {
        if (ws && ws.readyState === WebSocket.OPEN) {
          lastPingSentAt = Date.now();
          ws.send(JSON.stringify({ type: "ping" }));
        }
      }, 10000);
    });

    ws.addEventListener("message", (ev) => {
      logProtocol("IN", ev.data);
      try {
        const msg = JSON.parse(ev.data);
        handleServerMessage(msg);
      } catch {
        // Ignore malformed server payloads
      }
    });

    ws.addEventListener("close", () => {
      if (pingTimer) {
        clearInterval(pingTimer);
        pingTimer = null;
      }
      if (encEnabled) {
        wantEncOnReconnect = true;
        updateEncUi(false);
      }
      if (joined && !preventReconnect) {
        const delayMs = Math.min(15000, 1000 * (2 ** reconnectAttempt));
        reconnectAttempt += 1;
        setStatus(`Reconnecting... (${Math.round(delayMs / 1000)}s)`, false);
        reconnectTimer = setTimeout(() => {
          connectAndJoin(myNick, true);
        }, delayMs);
      } else {
        setStatus("Disconnected", false);
        if (joined && preventReconnect) {
          appendMessageRow({
            kind: "system",
            text: "Disconnected by server.",
          });
        }
      }
    });

    ws.addEventListener("error", () => {
      setStatus("Disconnected", false);
      if (!joined) {
        showJoinError("Could not connect to chat server. Please try again.");
      }
    });
  }

  joinForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const nick = nicknameInput.value.trim();
    if (!nick) {
      showJoinError("Please enter a nickname.");
      return;
    }
    if (nick.length > 20 || /\s/.test(nick)) {
      showJoinError("Nickname must be 1-20 characters with no spaces.");
      return;
    }
    connectAndJoin(nick);
  });

  function updateCharCounter() {
    const maxLen = messageInput.maxLength > 0 ? messageInput.maxLength : 500;
    charCounterEl.textContent = `${messageInput.value.length}/${maxLen}`;
  }

  messageForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = messageInput.value.trim();
    if (!text || !ws || ws.readyState !== WebSocket.OPEN) return;
    if (text.startsWith("/admin ")) {
      sendWs({ type: "auth", password: text.slice(7) });
    } else if (text === "/enc on" || text === "/enc off") {
      sendWs({ type: "cmd", name: "encryption", target: text.split(" ")[1] });
    } else if (encEnabled && aesKey && !text.startsWith("/")) {
      const crc = crc32(text);
      const token = await encryptText(text);
      sendWs({ type: "chat", text: token, enc: true, crc });
    } else {
      sendWs({ type: "chat", text, crc: crc32(text) });
    }
    messageInput.value = "";
    updateCharCounter();
  });

  demoToggleEl.addEventListener("change", () => {
    demoControlsEl.hidden = !demoToggleEl.checked;
  });

  demoCorruptBtn.addEventListener("click", async () => {
    const sample = "Demo corrupted message";
    const badCrc = (crc32(sample) ^ 0xffffffff) >>> 0;
    if (encEnabled && aesKey) {
      const token = await encryptText(sample);
      sendWs({ type: "chat", text: token, enc: true, crc: badCrc });
    } else {
      sendWs({ type: "chat", text: sample, crc: badCrc });
    }
  });

  demoSpamBtn.addEventListener("click", async () => {
    for (let i = 1; i <= 30; i++) {
      const msg = `Spam test #${i}`;
      const crc = crc32(msg);
      if (encEnabled && aesKey) {
        const token = await encryptText(msg);
        sendWs({ type: "chat", text: token, enc: true, crc });
      } else {
        sendWs({ type: "chat", text: msg, crc });
      }
    }
  });

  messageInput.addEventListener("input", () => {
    updateCharCounter();
    const now = Date.now();
    if (now - lastTypingSentAt < 2000) return;
    if (!messageInput.value.trim()) return;
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    lastTypingSentAt = now;
    sendWs({ type: "cmd", name: "typing", target: currentRoom });
  });

  encToggleEl.addEventListener("change", () => {
    const mode = encToggleEl.checked ? "on" : "off";
    sendWs({ type: "cmd", name: "encryption", target: mode });
  });

  protocolToggleBtn.addEventListener("click", () => {
    const show = protocolPanelEl.hidden;
    showSidePanel(show ? "protocol" : null);
  });

  layerMapToggleBtn.addEventListener("click", () => {
    const show = layerMapPanelEl.hidden;
    showSidePanel(show ? "layer" : null);
  });

  layerMapCloseBtn.addEventListener("click", () => {
    showSidePanel(null);
  });

  protocolClearBtn.addEventListener("click", () => {
    protocolLogEl.replaceChildren();
  });

  function waitForAck(expectedSeq, timeoutMs = 2000) {
    return new Promise((resolve) => {
      const timer = setTimeout(() => {
        if (pendingAckResolve) {
          pendingAckResolve = null;
          resolve(null);
        }
      }, timeoutMs);
      pendingAckResolve = (ack) => {
        clearTimeout(timer);
        resolve(ack && ack.seq === expectedSeq ? ack : null);
      };
    });
  }

  async function computeSha256Hex(arrayBuf) {
    if (!hasWebCrypto) return "";
    const digest = await crypto.subtle.digest("SHA-256", arrayBuf);
    return Array.from(new Uint8Array(digest))
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("");
  }

  sendFileBtn.addEventListener("click", async () => {
    const file = fileInputEl.files && fileInputEl.files[0];
    if (!file || !ws || ws.readyState !== WebSocket.OPEN) return;

    const chunkSize = 8192;
    const buf = await file.arrayBuffer();
    const bytes = new Uint8Array(buf);
    const totalChunks = Math.max(1, Math.ceil(bytes.length / chunkSize));
    let ackCount = 0;
    let retries = 0;
    let corruptOnce = corruptChunkToggleEl.checked;

    fileProgressWrapEl.hidden = false;
    fileProgressEl.value = 0;
    fileProgressEl.max = totalChunks;
    let shaNote = "";
    const sha256 = await computeSha256Hex(buf);
    if (!sha256) {
      shaNote = " | SHA-256 skipped (needs HTTPS/localhost)";
    }

    const startAckPromise = waitForAck(-1, 2000);
    sendWs({
      type: "file_start",
      name: file.name,
      size: bytes.length,
      chunk_size: chunkSize,
    });
    const startAck = await startAckPromise;
    if (!startAck || !startAck.ok) {
      fileStatusEl.textContent = "Server rejected file transfer.";
      return;
    }

    for (let seq = 0; seq < totalChunks; seq++) {
      const slice = bytes.slice(seq * chunkSize, (seq + 1) * chunkSize);
      const realCrc = crc32Bytes(slice);
      const dataB64 = bytesToB64(slice);

      let sentOk = false;
      let crcStatus = "CRC OK";
      for (let attempt = 0; attempt < 4; attempt++) {
        let sendCrc = realCrc;
        if (corruptOnce && seq === 0) {
          sendCrc = (realCrc ^ 0xffffffff) >>> 0;
          corruptOnce = false;
          crcStatus = "CRC corrupted (retrying)";
        }

        const ackPromise = waitForAck(seq, 2000);
        sendWs({ type: "file_chunk", seq, data: dataB64, crc: sendCrc });
        const ack = await ackPromise;
        if (ack && ack.ok) {
          sentOk = true;
          ackCount += 1;
          crcStatus = "CRC OK";
          break;
        }
        retries += 1;
      }

      fileProgressEl.value = seq + 1;
      fileStatusEl.textContent = `chunk ${seq + 1}/${totalChunks}, ACK ${ackCount}, retries ${retries}, ${crcStatus}${shaNote}`;
      if (!sentOk) {
        fileStatusEl.textContent = `Transfer failed at chunk ${seq} after 3 retries.`;
        return;
      }
    }

    sendWs({ type: "file_end", sha256 });
    fileInputEl.value = "";
  });

  function applyTheme(theme) {
    const isLight = theme === "light";
    document.documentElement.setAttribute("data-theme", isLight ? "light" : "dark");
    themeToggleBtn.textContent = isLight ? "Dark Mode" : "Light Mode";
    try {
      localStorage.setItem("netchat_theme", isLight ? "light" : "dark");
    } catch {
      // Ignore storage errors in restricted contexts
    }
  }

  try {
    const savedTheme = localStorage.getItem("netchat_theme");
    if (savedTheme === "light" || savedTheme === "dark") {
      applyTheme(savedTheme);
    }
  } catch {
    // Ignore storage errors
  }

  themeToggleBtn.addEventListener("click", () => {
    const current = document.documentElement.getAttribute("data-theme");
    applyTheme(current === "light" ? "dark" : "light");
  });

  if (!hasWebCrypto) {
    encToggleEl.disabled = true;
    encNoteEl.textContent = "Encryption needs HTTPS or localhost";
  }

  roomForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const room = roomInput.value.trim();
    if (!room) return;
    switchRoom(room);
    roomInput.value = "";
  });

  sidebarToggle.addEventListener("click", () => {
    chatSidebar.classList.toggle("open");
  });
})();
