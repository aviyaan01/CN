import { apiUrl, confirmModal, initAppShell, startGuidedTour, toast, toggleTheme, wsUrl } from "/static/js/ui.js";

(() => {
  const joinScreen = document.getElementById("join-screen");
  const chatScreen = document.getElementById("chat-screen");
  const joinForm = document.getElementById("join-form");
  const nicknameInput = document.getElementById("nickname-input");
  const joinBtn = document.getElementById("join-btn");
  const joinLiveHint = document.getElementById("join-live-hint");
  const joinError = document.getElementById("join-error");
  const takeTourBtn = document.getElementById("take-tour-btn");

  const roomTitle = document.getElementById("room-title");
  const adminBadge = document.getElementById("admin-badge");
  const meLabel = document.getElementById("me-label");
  const statusPill = document.getElementById("status-pill");
  const wsStatusEl = document.getElementById("chat-ws-status");
  const netLatencyEl = document.getElementById("net-latency");
  const topLockIcon = document.getElementById("top-lock-icon");

  const sidebarToggle = document.getElementById("sidebar-toggle");
  const chatSidebar = document.getElementById("chat-sidebar");
  const workspaceEl = document.getElementById("chat-workspace");
  const roomSearchEl = document.getElementById("room-search");
  const roomForm = document.getElementById("room-form");
  const roomInput = document.getElementById("room-input");
  const roomListEl = document.getElementById("room-list");
  const userListEl = document.getElementById("user-list");
  const onlineCountEl = document.getElementById("online-count");

  const announcementBanner = document.getElementById("announcement-banner");
  const announcementText = document.getElementById("announcement-text");
  const announcementClose = document.getElementById("announcement-close");
  const muteBanner = document.getElementById("mute-banner");
  const muteText = document.getElementById("mute-text");
  const roomTopicEl = document.getElementById("room-topic");
  const roomLockedBadge = document.getElementById("room-locked-badge");
  const roomRoBadge = document.getElementById("room-ro-badge");
  let muteCountdownTimer = null;
  let activePinnedAnnouncementId = null;

  const messagesEl = document.getElementById("messages");
  const chatSkeletonsEl = document.getElementById("chat-skeletons");
  const scrollLatestBtn = document.getElementById("scroll-latest-btn");
  const typingBar = document.getElementById("typing-indicator");
  const typingTextEl = document.getElementById("typing-text");

  const messageForm = document.getElementById("message-form");
  const messageInput = document.getElementById("message-input");
  const sendBtn = document.getElementById("send-btn");
  const charCounterEl = document.getElementById("char-counter");
  const slashPopupEl = document.getElementById("slash-popup");
  const emojiBtn = document.getElementById("emoji-btn");
  const emojiPopupEl = document.getElementById("emoji-popup");

  const attachBtn = document.getElementById("attach-btn");
  const fileInputEl = document.getElementById("file-input");
  const dropZoneEl = document.getElementById("chat-drop-zone");
  const dropOverlayEl = document.getElementById("drop-overlay");
  const fileProgressWrapEl = document.getElementById("file-progress-wrap");
  const fileRingEl = document.getElementById("file-ring");
  const fileStatusEl = document.getElementById("file-status");

  const encLockEl = document.getElementById("enc-lock");
  const encToggleEl = document.getElementById("enc-toggle");
  const encNoteEl = document.getElementById("enc-note");
  const demoToggleEl = document.getElementById("demo-toggle");
  const demoControlsEl = document.getElementById("demo-controls");
  const demoCorruptBtn = document.getElementById("demo-corrupt-btn");
  const demoSpamBtn = document.getElementById("demo-spam-btn");
  const corruptChunkToggleEl = document.getElementById("corrupt-chunk-toggle");

  const protocolToggleBtn = document.getElementById("protocol-toggle");
  const protocolPanelEl = document.getElementById("protocol-panel");
  const protocolLogEl = document.getElementById("protocol-log");
  const protocolClearBtn = document.getElementById("protocol-clear");

  const layerMapToggleBtn = document.getElementById("layer-map-toggle");
  const layerMapPanelEl = document.getElementById("layer-map-panel");
  const layerMapCloseBtn = document.getElementById("layer-map-close");

  const hasWebCrypto = Boolean(window.crypto && window.crypto.subtle);
  const utf8Enc = new TextEncoder();
  const utf8Dec = new TextDecoder();

  let ws = null;
  let myNick = "";
  let currentRoom = "general";
  let joined = false;
  let isAdmin = false;
  let lastUsers = [];
  let inHistoryBatch = false;
  let lastSender = null;
  let lastDayLabel = "";
  let unreadCount = 0;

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
  const knownRooms = new Map([["general", 0]]); // room -> unread count

  const EMOJIS = ["😀", "😂", "👍", "❤️", "🔥", "🎉", "👋", "🔒", "🚀", "✅", "⚠️", "🙏"];
  const SLASH_CMDS = [
    { cmd: "/msg", desc: "Private message <user> <text>" },
    { cmd: "/join", desc: "Join or create <room>" },
    { cmd: "/rooms", desc: "List active rooms" },
    { cmd: "/users", desc: "List room users" },
    { cmd: "/enc", desc: "Toggle encryption on|off" },
    { cmd: "/help", desc: "Show commands" },
    { cmd: "/admin", desc: "Authenticate admin <pw>" },
    { cmd: "/kick", desc: "Kick <user>", admin: true },
    { cmd: "/ban", desc: "Ban <user>", admin: true },
    { cmd: "/unban", desc: "Unban <user>", admin: true },
    { cmd: "/announce", desc: "Global banner <text>", admin: true },
    { cmd: "/bans", desc: "List banned users", admin: true },
  ];
  let slashMatches = [];
  let slashIdx = 0;

  // CRC32 lookup
  const CRC_TABLE = (() => {
    const tbl = new Uint32Array(256);
    for (let i = 0; i < 256; i++) {
      let c = i;
      for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
      tbl[i] = c >>> 0;
    }
    return tbl;
  })();

  function crc32Bytes(bytes) {
    let crc = 0xffffffff;
    for (let i = 0; i < bytes.length; i++) crc = CRC_TABLE[(crc ^ bytes[i]) & 0xff] ^ (crc >>> 8);
    return (crc ^ 0xffffffff) >>> 0;
  }

  function crc32(str) {
    return crc32Bytes(utf8Enc.encode(str));
  }

  function avatarColor(name) {
    const palette = ["#6366F1", "#0EA5E9", "#10B981", "#F59E0B", "#EC4899", "#8B5CF6"];
    let h = 0;
    for (let i = 0; i < name.length; i++) h = (h * 31 + name.charCodeAt(i)) >>> 0;
    return palette[h % palette.length];
  }

  function setStatus(text, state) {
    wsStatusEl.textContent = text;
    statusPill.className = "status-pill " + state;
    sendBtn.disabled = state !== "connected";
  }

  function formatTs(ts) {
    return typeof ts === "number"
      ? new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
      : new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }

  function formatDay(ts) {
    const d = typeof ts === "number" ? new Date(ts * 1000) : new Date();
    return d.toLocaleDateString();
  }

  function isNearBottom() {
    return messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 48;
  }

  function showEmptyStateIfNeeded() {
    if (messagesEl.children.length > 0) return;
    const empty = document.createElement("div");
    empty.className = "empty-chat";
    empty.id = "empty-chat-state";
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("width", "40");
    svg.setAttribute("height", "40");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.5");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", "M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z");
    svg.appendChild(path);
    const p = document.createElement("p");
    p.textContent = "No messages yet in this room. Say hello!";
    empty.append(svg, p);
    messagesEl.appendChild(empty);
  }

  function clearEmptyState() {
    document.getElementById("empty-chat-state")?.remove();
    chatSkeletonsEl?.remove();
  }

  function appendDivider(labelText) {
    clearEmptyState();
    const div = document.createElement("div");
    div.className = "divider-line";
    div.textContent = labelText;
    messagesEl.appendChild(div);
  }

  function appendMessageRow({ kind, sender, text, ts, isPrivate, isHistory, fileUrl, fileName, rawMsg }) {
    const stick = isNearBottom();
    clearEmptyState();

    const dayLbl = formatDay(ts);
    if (kind === "chat" && dayLbl !== lastDayLabel) {
      lastDayLabel = dayLbl;
      appendDivider(dayLbl);
    }

    if (kind === "system" || kind === "error") {
      lastSender = null;
      const pill = document.createElement("div");
      pill.className = kind === "error" ? "msg-error-pill" : "msg-system-pill";
      pill.textContent = text;
      messagesEl.appendChild(pill);
    } else {
      const isOwn = sender === myNick || (typeof sender === "string" && sender.startsWith(`${myNick} ->`));
      const grouped = lastSender === sender;
      lastSender = sender;

      const wrap = document.createElement("div");
      wrap.className = "msg-wrap " + (isOwn ? "own" : "other") + (grouped ? " grouped" : "");
      if (rawMsg && rawMsg.id) wrap.dataset.msgId = String(rawMsg.id);

      const avatar = document.createElement("div");
      avatar.className = "avatar";
      avatar.style.background = avatarColor(sender);
      avatar.textContent = sender.slice(0, 2).toUpperCase();

      const bubble = document.createElement("div");
      bubble.className = "msg-bubble" + (isPrivate ? " private" : "") + (isHistory ? " history" : "");

      const meta = document.createElement("div");
      meta.className = "msg-meta";
      const sName = document.createElement("strong");
      sName.textContent = isPrivate ? `🔒 ${sender} (private)` : sender;
      const tSpan = document.createElement("span");
      tSpan.className = "msg-hover-time";
      tSpan.textContent = formatTs(ts);
      meta.append(sName, tSpan);

      if (rawMsg) {
        const traceBtn = document.createElement("button");
        traceBtn.type = "button";
        traceBtn.className = "btn-mini";
        traceBtn.textContent = "Trace";
        traceBtn.addEventListener("click", () => renderLayerMap(rawMsg));
        meta.appendChild(traceBtn);

        if (rawMsg.id && !isOwn) {
          const reportBtn = document.createElement("button");
          reportBtn.type = "button";
          reportBtn.className = "btn-mini msg-hover-btn";
          reportBtn.textContent = "Report";
          reportBtn.addEventListener("click", () => openReportPrompt(rawMsg.id, sender));
          meta.appendChild(reportBtn);
        }
      }

      const body = document.createElement("div");
      body.className = "msg-text";
      body.textContent = text;
      bubble.append(meta, body);

      if (typeof fileUrl === "string" && fileUrl.startsWith("/files/")) {
        const card = document.createElement("div");
        card.className = "file-card";
        const link = document.createElement("a");
        link.href = apiUrl(fileUrl);
        link.download = fileName || "download";
        link.textContent = `Download ${fileName || "file"}`;
        card.appendChild(link);
        bubble.appendChild(card);
      }

      wrap.append(avatar, bubble);
      messagesEl.appendChild(wrap);
    }

    if (stick || sender === myNick) {
      messagesEl.scrollTop = messagesEl.scrollHeight;
      unreadCount = 0;
      scrollLatestBtn.hidden = true;
    } else {
      unreadCount += 1;
      scrollLatestBtn.textContent = `Scroll to latest (${unreadCount})`;
      scrollLatestBtn.hidden = false;
    }
  }

  function renderRooms() {
    const q = roomSearchEl.value.trim().toLowerCase();
    roomListEl.replaceChildren();
    for (const room of Array.from(knownRooms.keys()).sort()) {
      if (q && !room.toLowerCase().includes(q)) continue;
      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "sidebar-item" + (room === currentRoom ? " active" : "");
      const nameSpan = document.createElement("span");
      nameSpan.textContent = `#${room}`;
      btn.appendChild(nameSpan);
      const unread = knownRooms.get(room) || 0;
      if (unread > 0 && room !== currentRoom) {
        const badge = document.createElement("span");
        badge.className = "pill";
        badge.textContent = String(unread);
        btn.appendChild(badge);
      }
      btn.addEventListener("click", () => switchRoom(room));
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
      const left = document.createElement("span");
      left.style.display = "inline-flex";
      left.style.alignItems = "center";
      left.style.gap = "8px";
      const dot = document.createElement("span");
      dot.className = "presence-dot";
      const nm = document.createElement("span");
      nm.textContent = user === myNick ? `${user} (you)` : user;
      left.append(dot, nm);
      btn.appendChild(left);
      btn.addEventListener("click", () => {
        messageInput.value = `/msg ${user} `;
        messageInput.focus();
        chatSidebar.classList.remove("open");
      });
      li.appendChild(btn);

      if (isAdmin && user !== myNick) {
        const actions = document.createElement("div");
        actions.className = "user-actions";

        const kickBtn = document.createElement("button");
        kickBtn.type = "button";
        kickBtn.className = "btn-mini btn-warn";
        kickBtn.textContent = "Kick";
        kickBtn.addEventListener("click", async () => {
          const ok = await confirmModal({
            title: `Kick ${user}?`,
            body: `${user} will be disconnected from the room.`,
            confirmText: "Kick",
            danger: true,
          });
          if (ok) sendWs({ type: "cmd", name: "kick", target: user });
        });

        const banBtn = document.createElement("button");
        banBtn.type = "button";
        banBtn.className = "btn-mini btn-danger";
        banBtn.textContent = "Ban";
        banBtn.addEventListener("click", async () => {
          const ok = await confirmModal({
            title: `Ban ${user}?`,
            body: `${user} will be kicked and blocked from rejoining.`,
            confirmText: "Ban",
            danger: true,
          });
          if (ok) sendWs({ type: "cmd", name: "ban", target: user });
        });

        actions.append(kickBtn, banBtn);
        li.appendChild(actions);
      }

      userListEl.appendChild(li);
    }
  }

  function logProtocol(direction, obj) {
    const row = document.createElement("div");
    row.className = "proto-entry " + (direction === "OUT" ? "proto-out" : "proto-in");
    const span = document.createElement("span");
    span.className = "mono";
    span.textContent = `${direction}: ${typeof obj === "string" ? obj : JSON.stringify(obj)}`;
    row.appendChild(span);
    protocolLogEl.appendChild(row);
    while (protocolLogEl.children.length > 100) protocolLogEl.removeChild(protocolLogEl.firstChild);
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
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return bytes;
  }

  function bytesToB64(bytes) {
    let bin = "";
    for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin);
  }

  async function handleHelloKeyExchange(pubkeyPem) {
    if (!hasWebCrypto) {
      encToggleEl.disabled = true;
      encNoteEl.textContent = "Encryption needs HTTPS or localhost";
      return;
    }
    try {
      const clean = pubkeyPem.replace("-----BEGIN PUBLIC KEY-----", "").replace("-----END PUBLIC KEY-----", "").replace(/\s+/g, "");
      const rsaPub = await crypto.subtle.importKey("spki", b64ToBytes(clean).buffer, { name: "RSA-OAEP", hash: "SHA-256" }, false, ["encrypt"]);
      aesKey = await crypto.subtle.generateKey({ name: "AES-GCM", length: 256 }, true, ["encrypt", "decrypt"]);
      const rawAes = await crypto.subtle.exportKey("raw", aesKey);
      const wrapped = await crypto.subtle.encrypt({ name: "RSA-OAEP" }, rsaPub, rawAes);
      sendWs({ type: "key", enc_key: bytesToB64(new Uint8Array(wrapped)) });
    } catch {
      encToggleEl.disabled = true;
      encNoteEl.textContent = "Key exchange failed";
    }
  }

  async function encryptText(plaintext) {
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const ct = await crypto.subtle.encrypt({ name: "AES-GCM", iv }, aesKey, utf8Enc.encode(plaintext));
    const ctBytes = new Uint8Array(ct);
    const combined = new Uint8Array(iv.length + ctBytes.length);
    combined.set(iv, 0);
    combined.set(ctBytes, iv.length);
    return bytesToB64(combined);
  }

  async function decryptText(tokenB64) {
    const combined = b64ToBytes(tokenB64);
    const plainBuf = await crypto.subtle.decrypt({ name: "AES-GCM", iv: combined.slice(0, 12) }, aesKey, combined.slice(12));
    return utf8Dec.decode(plainBuf);
  }

  function updateEncUi(on) {
    encEnabled = on;
    encToggleEl.checked = on;
    encLockEl.textContent = on ? "🔒" : "🔓";
    topLockIcon.hidden = !on;
  }

  function showSidePanel(name) {
    protocolPanelEl.hidden = name !== "protocol";
    layerMapPanelEl.hidden = name !== "layer";
    workspaceEl.classList.toggle("with-side", name !== null);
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
      ttl_note: "IPv4 packet with TTL",
      link_note: "MAC addresses are not visible to the app; see arp -a and Wireshark",
    };
    document.getElementById("layer-app-proto").textContent = info.protocol_ws;
    document.getElementById("layer-app-data").textContent = JSON.stringify(rawMsg);
    document.getElementById("layer-trans-info").textContent = `TCP | ${info.client_port} -> ${info.web_port} (TCP: ${info.tcp_port})`;
    document.getElementById("layer-net-info").textContent = `IP | ${info.client_ip} -> ${info.server_ip}`;
    document.getElementById("layer-net-ttl").textContent = info.ttl_note;
    document.getElementById("layer-link-info").textContent = info.link_note;
  }

  async function loadLayerInfo() {
    try {
      const res = await fetch(apiUrl("/api/layer-info"));
      if (res.ok) layerInfo = await res.json();
    } catch {
      // Optional
    }
  }

  function showUserTyping(user) {
    if (!user || user === myNick) return;
    if (activeTypers.has(user)) clearTimeout(activeTypers.get(user));
    activeTypers.set(
      user,
      setTimeout(() => {
        activeTypers.delete(user);
        renderTyping();
      }, 3000)
    );
    renderTyping();
  }

  function renderTyping() {
    if (activeTypers.size === 0) {
      typingBar.hidden = true;
      return;
    }
    const names = Array.from(activeTypers.keys());
    typingTextEl.textContent = names.length === 1 ? `${names[0]} is typing...` : `${names.join(", ")} are typing...`;
    typingBar.hidden = false;
  }

  function switchRoom(roomName) {
    const clean = roomName.trim();
    if (!clean || !ws || ws.readyState !== WebSocket.OPEN) return;
    knownRooms.set(clean, 0);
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
        netLatencyEl.textContent = `${Date.now() - lastPingSentAt}ms`;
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
        encNoteEl.textContent = "AES-256-GCM ready";
        if (wantEncOnReconnect) {
          wantEncOnReconnect = false;
          sendWs({ type: "cmd", name: "encryption", target: "on" });
        }
      }
      return;
    }
    if (msg.type === "cmd" && msg.name === "typing") {
      if (!msg.target || msg.target === currentRoom) showUserTyping(msg.user);
      return;
    }
    if (msg.type === "cmd" && msg.name === "warn") {
      toast(`Warning: ${msg.text || "Please follow chat rules."}`, "warning", 6000);
      appendMessageRow({ kind: "error", text: `⚠️ Warning: ${msg.text || ""}` });
      return;
    }
    if (msg.type === "cmd" && msg.name === "muted") {
      showMuteBanner(msg.until_ts, msg.reason);
      return;
    }
    if (msg.type === "cmd" && msg.name === "unmuted") {
      clearMuteBanner();
      toast("You have been unmuted.", "info");
      return;
    }
    if (msg.type === "cmd" && msg.name === "message_deleted") {
      const targetWrap = messagesEl.querySelector(`[data-msg-id="${msg.id}"]`);
      if (targetWrap) {
        const bodyEl = targetWrap.querySelector(".msg-text");
        if (bodyEl) {
          bodyEl.textContent = "message removed by moderator";
          bodyEl.classList.add("msg-removed");
        }
      }
      return;
    }
    if (msg.type === "cmd" && msg.name === "room_updated" && msg.meta) {
      if (roomTopicEl) roomTopicEl.textContent = msg.meta.topic ? `— ${msg.meta.topic}` : "";
      if (roomLockedBadge) roomLockedBadge.hidden = !msg.meta.locked;
      if (roomRoBadge) roomRoBadge.hidden = !msg.meta.read_only;
      return;
    }
    if (msg.type === "cmd" && msg.name === "announcement_removed") {
      if (activePinnedAnnouncementId === msg.id) {
        activePinnedAnnouncementId = null;
        announcementBanner.hidden = true;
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
      if (errText.includes("kicked by admin") || errText.includes("banned by admin") || errText.includes("Invalid admin password")) {
        preventReconnect = true;
      }
      if (!joined) {
        joinBtn.disabled = false;
        joinBtn.textContent = "Join Chat";
        joinError.textContent = errText;
        joinError.hidden = false;
      } else {
        toast(errText, "error");
        appendMessageRow({ kind: "error", text: errText });
      }
      return;
    }

    if (!joined && (msg.type === "join" || msg.type === "users")) {
      joined = true;
      joinBtn.disabled = false;
      joinBtn.textContent = "Join Chat";
      joinScreen.hidden = true;
      chatScreen.hidden = false;
      meLabel.textContent = `@${myNick}`;
      renderRooms();
      showEmptyStateIfNeeded();
      messageInput.focus();
      toast(`Joined #${currentRoom}`, "success");
      if (currentRoom !== "general") sendWs({ type: "join", room: currentRoom });
    }

    if (msg.type === "users") {
      if (msg.room) {
        currentRoom = msg.room;
        knownRooms.set(currentRoom, 0);
        roomTitle.textContent = `#${currentRoom}`;
        messageInput.placeholder = `Message #${currentRoom} or type / for commands...`;
        renderRooms();
      }
      renderUsers(Array.isArray(msg.users) ? msg.users : []);
      return;
    }

    if (msg.type === "join") {
      if (msg.user === myNick && msg.room) {
        currentRoom = msg.room;
        knownRooms.set(currentRoom, 0);
        roomTitle.textContent = `#${currentRoom}`;
        renderRooms();
      }
      appendMessageRow({ kind: "system", text: `${msg.user} joined #${msg.room || currentRoom}`, ts: msg.ts });
      return;
    }

    if (msg.type === "leave") {
      appendMessageRow({ kind: "system", text: `${msg.user} left #${msg.room || currentRoom}`, ts: msg.ts });
      return;
    }

    if (msg.type === "chat") {
      if (msg.admin === true) {
        isAdmin = true;
        adminBadge.hidden = false;
        renderUsers(lastUsers);
        toast("Authenticated as admin", "success");
      }
      if (typeof msg.encryption === "boolean") updateEncUi(msg.encryption);

      let displayText = msg.text || "";
      if (msg.enc === true && aesKey) {
        try {
          displayText = await decryptText(displayText);
        } catch {
          displayText = "[decryption error]";
        }
      }
      if (typeof msg.crc === "number" && msg.crc !== crc32(displayText)) {
        appendMessageRow({ kind: "error", text: `CRC32 mismatch from ${msg.from || "server"}` });
      }
      if (msg.announcement === true) {
        activePinnedAnnouncementId = msg.id || null;
        announcementText.textContent = displayText;
        announcementBanner.hidden = false;
        return;
      }

      const isHistory = Boolean(msg.history);
      if (isHistory && !inHistoryBatch) {
        inHistoryBatch = true;
        appendDivider("earlier messages");
      } else if (!isHistory && inHistoryBatch) {
        inHistoryBatch = false;
      }

      const sender = msg.from || "?";
      const label = msg.private && msg.to && sender === myNick ? `${sender} -> ${msg.to}` : sender;
      appendMessageRow({
        kind: "chat",
        sender: label,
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
    if (reconnectTimer) clearTimeout(reconnectTimer);
    if (pingTimer) clearInterval(pingTimer);
    if (ws) ws.close();

    myNick = nick;
    if (!isReconnect) {
      joined = false;
      preventReconnect = false;
      reconnectAttempt = 0;
      joinError.hidden = true;
      joinBtn.disabled = true;
      joinBtn.textContent = "Connecting...";
    }
    aesKey = null;
    inHistoryBatch = false;

    setStatus(isReconnect ? "Reconnecting..." : "Connecting...", "");
    ws = new WebSocket(wsUrl("/ws"));

    ws.addEventListener("open", () => {
      reconnectAttempt = 0;
      setStatus("Connected", "connected");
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
        handleServerMessage(JSON.parse(ev.data));
      } catch {
        // Ignore
      }
    });

    ws.addEventListener("close", () => {
      if (pingTimer) clearInterval(pingTimer);
      if (encEnabled) {
        wantEncOnReconnect = true;
        updateEncUi(false);
      }
      if (joined && !preventReconnect) {
        const delayMs = Math.min(15000, 1000 * 2 ** reconnectAttempt);
        reconnectAttempt += 1;
        setStatus(`Reconnecting (${Math.round(delayMs / 1000)}s)...`, "disconnected");
        reconnectTimer = setTimeout(() => connectAndJoin(myNick, true), delayMs);
      } else {
        setStatus("Disconnected", "disconnected");
      }
    });

    ws.addEventListener("error", () => {
      setStatus("Disconnected", "disconnected");
      if (!joined) {
        joinBtn.disabled = false;
        joinBtn.textContent = "Join Chat";
        joinError.textContent = "Could not connect to server.";
        joinError.hidden = false;
      }
    });
  }

  // Live join validation
  nicknameInput.addEventListener("input", () => {
    const val = nicknameInput.value.trim();
    if (!val) {
      joinLiveHint.hidden = true;
      return;
    }
    if (val.length > 20 || /\s/.test(val)) {
      joinLiveHint.textContent = "1–20 characters with no spaces.";
      joinLiveHint.hidden = false;
    } else {
      joinLiveHint.hidden = true;
    }
  });

  joinForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const nick = nicknameInput.value.trim();
    if (!nick || nick.length > 20 || /\s/.test(nick)) {
      joinError.textContent = "Nickname must be 1–20 characters with no spaces.";
      joinError.hidden = false;
      return;
    }
    connectAndJoin(nick);
  });

  // Auto-growing textarea + Enter to send + Slash autocomplete
  function updateComposer() {
    messageInput.style.height = "auto";
    messageInput.style.height = Math.min(120, messageInput.scrollHeight) + "px";
    charCounterEl.textContent = `${messageInput.value.length}/${messageInput.maxLength}`;

    const val = messageInput.value;
    if (val.startsWith("/") && !val.includes(" ")) {
      slashMatches = SLASH_CMDS.filter((c) => (!c.admin || isAdmin) && c.cmd.startsWith(val.toLowerCase()));
      if (slashMatches.length > 0) {
        slashIdx = 0;
        renderSlashPopup();
        return;
      }
    }
    slashPopupEl.hidden = true;
  }

  function renderSlashPopup() {
    slashPopupEl.replaceChildren();
    slashMatches.forEach((item, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "slash-item" + (idx === slashIdx ? " active" : "");
      const cSpan = document.createElement("strong");
      cSpan.textContent = item.cmd;
      const dSpan = document.createElement("span");
      dSpan.className = "muted";
      dSpan.textContent = item.desc;
      btn.append(cSpan, dSpan);
      btn.addEventListener("click", () => {
        messageInput.value = item.cmd + " ";
        slashPopupEl.hidden = true;
        messageInput.focus();
      });
      slashPopupEl.appendChild(btn);
    });
    slashPopupEl.hidden = false;
  }

  messageInput.addEventListener("keydown", (e) => {
    if (!slashPopupEl.hidden) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        slashIdx = (slashIdx + 1) % slashMatches.length;
        renderSlashPopup();
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        slashIdx = (slashIdx - 1 + slashMatches.length) % slashMatches.length;
        renderSlashPopup();
        return;
      }
      if (e.key === "Tab" || (e.key === "Enter" && slashMatches[slashIdx])) {
        e.preventDefault();
        messageInput.value = slashMatches[slashIdx].cmd + " ";
        slashPopupEl.hidden = true;
        return;
      }
    }
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      messageForm.requestSubmit();
    }
  });

  messageInput.addEventListener("input", () => {
    updateComposer();
    const now = Date.now();
    if (now - lastTypingSentAt < 2000 || !messageInput.value.trim()) return;
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    lastTypingSentAt = now;
    sendWs({ type: "cmd", name: "typing", target: currentRoom });
  });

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
    slashPopupEl.hidden = true;
    updateComposer();
  });

  // Emoji picker
  EMOJIS.forEach((em) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "emoji-btn";
    b.textContent = em;
    b.addEventListener("click", () => {
      messageInput.value += em;
      emojiPopupEl.hidden = true;
      updateComposer();
      messageInput.focus();
    });
    emojiPopupEl.appendChild(b);
  });
  emojiBtn.addEventListener("click", () => {
    emojiPopupEl.hidden = !emojiPopupEl.hidden;
  });

  // Scroll to latest
  scrollLatestBtn.addEventListener("click", () => {
    messagesEl.scrollTop = messagesEl.scrollHeight;
    unreadCount = 0;
    scrollLatestBtn.hidden = true;
  });

  // Rooms & sidebar
  roomSearchEl.addEventListener("input", renderRooms);
  roomForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const r = roomInput.value.trim();
    if (r) switchRoom(r);
    roomInput.value = "";
  });
  sidebarToggle.addEventListener("click", () => chatSidebar.classList.toggle("open"));
  announcementClose.addEventListener("click", () => (announcementBanner.hidden = true));

  function clearMuteBanner() {
    if (muteCountdownTimer) {
      clearInterval(muteCountdownTimer);
      muteCountdownTimer = null;
    }
    if (muteBanner) muteBanner.hidden = true;
  }

  function showMuteBanner(untilTs, reason) {
    clearMuteBanner();
    if (!muteBanner || !muteText) return;
    const update = () => {
      const rem = Math.max(0, Math.floor(untilTs - Date.now() / 1000));
      if (rem <= 0) {
        clearMuteBanner();
        return;
      }
      const rTxt = reason ? ` (${reason})` : "";
      muteText.textContent = `You are muted for ${rem}s${rTxt}.`;
      muteBanner.hidden = false;
    };
    update();
    muteCountdownTimer = setInterval(update, 1000);
  }

  function openReportPrompt(msgId, sender) {
    const backdrop = document.createElement("div");
    backdrop.className = "modal-backdrop";
    const card = document.createElement("div");
    card.className = "modal-card";
    card.setAttribute("role", "dialog");
    card.setAttribute("aria-modal", "true");

    const title = document.createElement("h2");
    title.className = "section-title";
    title.textContent = `Report message from ${sender}`;

    const form = document.createElement("form");
    form.style.cssText = "display:flex;flex-direction:column;gap:10px;margin-top:8px;";

    const select = document.createElement("select");
    for (const opt of ["spam", "abuse", "harassment", "other"]) {
      const o = document.createElement("option");
      o.value = opt;
      o.textContent = opt.charAt(0).toUpperCase() + opt.slice(1);
      select.appendChild(o);
    }

    const note = document.createElement("input");
    note.type = "text";
    note.maxLength = 120;
    note.placeholder = "Optional note...";

    const row = document.createElement("div");
    row.style.cssText = "display:flex;justify-content:flex-end;gap:8px;";
    const cancel = document.createElement("button");
    cancel.type = "button";
    cancel.className = "btn";
    cancel.textContent = "Cancel";
    const submit = document.createElement("button");
    submit.type = "submit";
    submit.className = "btn btn-danger";
    submit.textContent = "Submit Report";
    row.append(cancel, submit);

    form.append(select, note, row);
    card.append(title, form);
    backdrop.appendChild(card);
    document.body.appendChild(backdrop);

    const close = () => backdrop.remove();
    cancel.onclick = close;
    backdrop.onclick = (e) => { if (e.target === backdrop) close(); };
    form.onsubmit = (e) => {
      e.preventDefault();
      const extra = note.value.trim();
      const reasonText = extra ? `${select.value}: ${extra}` : select.value;
      sendWs({ type: "cmd", name: "report", target: String(msgId), text: reasonText });
      toast("Report submitted to moderators.", "info");
      close();
    };
    select.focus();
  }

  // Encryption & Demo tools
  encToggleEl.addEventListener("change", () => {
    sendWs({ type: "cmd", name: "encryption", target: encToggleEl.checked ? "on" : "off" });
  });
  demoToggleEl.addEventListener("change", () => (demoControlsEl.hidden = !demoToggleEl.checked));
  demoCorruptBtn.addEventListener("click", async () => {
    const sample = "Demo corrupted message";
    const badCrc = (crc32(sample) ^ 0xffffffff) >>> 0;
    if (encEnabled && aesKey) {
      sendWs({ type: "chat", text: await encryptText(sample), enc: true, crc: badCrc });
    } else {
      sendWs({ type: "chat", text: sample, crc: badCrc });
    }
  });
  demoSpamBtn.addEventListener("click", async () => {
    for (let i = 1; i <= 30; i++) {
      const msg = `Spam #${i}`;
      const crc = crc32(msg);
      if (encEnabled && aesKey) {
        sendWs({ type: "chat", text: await encryptText(msg), enc: true, crc });
      } else {
        sendWs({ type: "chat", text: msg, crc });
      }
    }
  });

  // File upload + Drag & Drop
  function waitForAck(seq, timeoutMs = 2000) {
    return new Promise((resolve) => {
      const t = setTimeout(() => {
        if (pendingAckResolve) {
          pendingAckResolve = null;
          resolve(null);
        }
      }, timeoutMs);
      pendingAckResolve = (ack) => {
        clearTimeout(t);
        resolve(ack && ack.seq === seq ? ack : null);
      };
    });
  }

  async function uploadFile(file) {
    if (!file || !ws || ws.readyState !== WebSocket.OPEN) return;
    const chunkSize = 8192;
    const buf = await file.arrayBuffer();
    const bytes = new Uint8Array(buf);
    const total = Math.max(1, Math.ceil(bytes.length / chunkSize));
    let acks = 0;
    let retries = 0;
    let corruptOnce = corruptChunkToggleEl.checked;

    fileProgressWrapEl.hidden = false;
    const circumference = 94.2;
    let sha256 = "";
    if (hasWebCrypto) {
      const digest = await crypto.subtle.digest("SHA-256", buf);
      sha256 = Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, "0")).join("");
    }

    const startP = waitForAck(-1, 2000);
    sendWs({ type: "file_start", name: file.name, size: bytes.length, chunk_size: chunkSize });
    const startAck = await startP;
    if (!startAck || !startAck.ok) {
      fileStatusEl.textContent = "Rejected file transfer";
      return;
    }

    for (let seq = 0; seq < total; seq++) {
      const slice = bytes.slice(seq * chunkSize, (seq + 1) * chunkSize);
      const realCrc = crc32Bytes(slice);
      const b64 = bytesToB64(slice);
      let ok = false;
      for (let attempt = 0; attempt < 4; attempt++) {
        const sendCrc = corruptOnce && seq === 0 ? (corruptOnce = false, (realCrc ^ 0xffffffff) >>> 0) : realCrc;
        const p = waitForAck(seq, 2000);
        sendWs({ type: "file_chunk", seq, data: b64, crc: sendCrc });
        const ack = await p;
        if (ack && ack.ok) {
          ok = true;
          acks += 1;
          break;
        }
        retries += 1;
      }
      fileRingEl.style.strokeDashoffset = String(circumference * (1 - (seq + 1) / total));
      fileStatusEl.textContent = `${file.name}: chunk ${seq + 1}/${total}, ACK ${acks}, retries ${retries}`;
      if (!ok) {
        toast("File transfer failed", "error");
        return;
      }
    }
    sendWs({ type: "file_end", sha256 });
    toast(`Uploaded ${file.name}`, "success");
    setTimeout(() => (fileProgressWrapEl.hidden = true), 2500);
  }

  attachBtn.addEventListener("click", () => fileInputEl.click());
  fileInputEl.addEventListener("change", () => {
    if (fileInputEl.files && fileInputEl.files[0]) uploadFile(fileInputEl.files[0]);
    fileInputEl.value = "";
  });

  dropZoneEl.addEventListener("dragover", (e) => {
    e.preventDefault();
    dropOverlayEl.hidden = false;
  });
  dropZoneEl.addEventListener("dragleave", () => (dropOverlayEl.hidden = true));
  dropZoneEl.addEventListener("drop", (e) => {
    e.preventDefault();
    dropOverlayEl.hidden = true;
    if (e.dataTransfer?.files?.[0]) uploadFile(e.dataTransfer.files[0]);
  });

  protocolToggleBtn.addEventListener("click", () => showSidePanel(protocolPanelEl.hidden ? "protocol" : null));
  layerMapToggleBtn.addEventListener("click", () => showSidePanel(layerMapPanelEl.hidden ? "layer" : null));
  layerMapCloseBtn.addEventListener("click", () => showSidePanel(null));
  protocolClearBtn.addEventListener("click", () => protocolLogEl.replaceChildren());
  takeTourBtn.addEventListener("click", () => startGuidedTour(true));

  if (!hasWebCrypto) {
    encToggleEl.disabled = true;
    encNoteEl.textContent = "Encryption needs HTTPS or localhost";
  }

  initAppShell([
    { label: "Toggle AES-GCM Encryption", hint: "Crypto", action: () => !encToggleEl.disabled && encToggleEl.click() },
    { label: "Toggle Protocol Viewer", hint: "Debug", action: () => protocolToggleBtn.click() },
    { label: "Toggle Layer Map", hint: "TCP/IP", action: () => layerMapToggleBtn.click() },
  ]);
})();
