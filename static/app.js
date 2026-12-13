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
  const messageForm = document.getElementById("message-form");
  const messageInput = document.getElementById("message-input");

  let ws = null;
  let myNick = "";
  let currentRoom = "general";
  let joined = false;
  let isAdmin = false;
  let lastUsers = [];
  let inHistoryBatch = false;
  const knownRooms = new Set(["general"]);

  function setStatus(text, connected) {
    wsStatusEl.textContent = text;
    wsStatusEl.className =
      "ws-badge " + (connected ? "ws-connected" : "ws-reconnecting");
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
    const div = document.createElement("div");
    div.className = "history-divider";
    div.textContent = labelText;
    messagesEl.appendChild(div);
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function appendMessageRow({ kind, sender, text, ts, isPrivate, isAnnouncement, isHistory }) {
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

      const body = document.createElement("div");
      body.className = "msg-text";
      body.textContent = text;

      row.appendChild(meta);
      row.appendChild(body);
    }

    messagesEl.appendChild(row);
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function switchRoom(roomName) {
    const clean = roomName.trim();
    if (!clean || !ws || ws.readyState !== WebSocket.OPEN) return;
    knownRooms.add(clean);
    ws.send(JSON.stringify({ type: "join", room: clean }));
    chatSidebar.classList.remove("open");
  }

  function handleServerMessage(msg) {
    if (msg.type === "ping") {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "pong", id: msg.id }));
      }
      return;
    }

    if (msg.type === "error") {
      if (!joined) {
        showJoinError(msg.text || "Could not join.");
      } else {
        appendMessageRow({ kind: "error", text: msg.text || "Error" });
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
      if (msg.announcement === true) {
        appendMessageRow({
          kind: "chat",
          text: msg.text || "",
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
        sender: label,
        text: msg.text || "",
        ts: msg.ts,
        isPrivate: Boolean(msg.private),
        isHistory,
      });
    }
  }

  function connectAndJoin(nick) {
    if (ws) {
      ws.close();
    }
    myNick = nick;
    joined = false;
    joinError.hidden = true;

    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${protocol}//${window.location.host}/ws`;
    setStatus("Connecting...", false);
    ws = new WebSocket(url);

    ws.addEventListener("open", () => {
      setStatus("Connected", true);
      ws.send(JSON.stringify({ type: "join", user: myNick }));
    });

    ws.addEventListener("message", (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        handleServerMessage(msg);
      } catch {
        // Ignore malformed server payloads
      }
    });

    ws.addEventListener("close", () => {
      setStatus("Disconnected", false);
      if (joined) {
        appendMessageRow({
          kind: "system",
          text: "Disconnected from server. Refresh to rejoin.",
        });
      }
    });

    ws.addEventListener("error", () => {
      setStatus("Disconnected", false);
    });
  }

  joinForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const nick = nicknameInput.value.trim();
    if (!nick) {
      showJoinError("Please enter a nickname.");
      return;
    }
    connectAndJoin(nick);
  });

  messageForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const text = messageInput.value.trim();
    if (!text || !ws || ws.readyState !== WebSocket.OPEN) return;
    if (text.startsWith("/admin ")) {
      ws.send(JSON.stringify({ type: "auth", password: text.slice(7) }));
    } else {
      ws.send(JSON.stringify({ type: "chat", text }));
    }
    messageInput.value = "";
  });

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
