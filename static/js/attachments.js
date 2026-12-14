/**
 * Attachments module for NetChat (Phase A).
 * Handles attach menu, drag-and-drop, clipboard paste, preview modal,
 * client-side thumbnails, chunked WebSocket upload (CRC32 + ACK/retry + SHA-256),
 * offline upload queueing, image/video/file bubbles, lightbox, and shared media drawer.
 * All user strings are rendered with textContent (never innerHTML).
 */

const ALLOWED_EXTS = new Set([
  ".png", ".jpg", ".jpeg", ".webp", ".gif",
  ".mp4", ".webm", ".weba", ".ogg", ".oga", ".mp3", ".m4a", ".wav",
  ".pdf", ".txt", ".zip", ".docx", ".xlsx", ".pptx",
]);
const BLOCKED_EXTS = new Set([".svg", ".svgz", ".html", ".htm", ".xhtml", ".exe", ".bat", ".sh"]);
const MAX_MULTI_FILES = 10;

// CRC32 lookup table (reused from legacy static/app.js)
const CRC_TABLE = (() => {
  const tbl = new Uint32Array(256);
  for (let i = 0; i < 256; i++) {
    let c = i;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    tbl[i] = c >>> 0;
  }
  return tbl;
})();

export function crc32Bytes(bytes) {
  let crc = 0xffffffff;
  for (let i = 0; i < bytes.length; i++) {
    crc = CRC_TABLE[(crc ^ bytes[i]) & 0xff] ^ (crc >>> 8);
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function bytesToB64(bytes) {
  let bin = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    bin += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(bin);
}

export function formatBytes(n) {
  const v = Number(n || 0);
  if (v < 1024) return `${v} B`;
  if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`;
  return `${(v / (1024 * 1024)).toFixed(2)} MB`;
}

function fileExt(name) {
  const idx = String(name || "").lastIndexOf(".");
  return idx >= 0 ? name.slice(idx).toLowerCase() : "";
}

function detectFileKind(file) {
  const ext = fileExt(file.name);
  const mime = (file.type || "").toLowerCase();
  if (mime.startsWith("image/") && ext !== ".svg") return "image";
  if ([".png", ".jpg", ".jpeg", ".webp", ".gif"].includes(ext)) return "image";
  if (mime.startsWith("video/") || [".mp4", ".webm"].includes(ext)) return "video";
  if (mime.startsWith("audio/") || [".weba", ".ogg", ".oga", ".mp3", ".m4a", ".wav"].includes(ext)) return "audio";
  return "file";
}

function makeSvg(pathD, size = 18) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("width", String(size));
  svg.setAttribute("height", String(size));
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "2");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  const p = document.createElementNS("http://www.w3.org/2000/svg", "path");
  p.setAttribute("d", pathD);
  svg.appendChild(p);
  return svg;
}

function fileTypeIcon(ext) {
  if (ext === ".pdf") return makeSvg("M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z M14 2v6h6 M9 15h6", 20);
  if ([".zip"].includes(ext)) return makeSvg("M21 8v13H3V8 M1 3h22v5H1z M10 12h4", 20);
  if ([".mp3", ".ogg", ".wav", ".m4a", ".weba"].includes(ext)) return makeSvg("M9 18V5l12-2v13 M6 18a3 3 0 1 1 0-6 3 3 0 0 1 0 6z", 20);
  return makeSvg("M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z M14 2v6h6", 20);
}

async function generateImageThumb(file) {
  return new Promise((resolve) => {
    const img = new Image();
    const url = URL.createObjectURL(file);
    img.onload = () => {
      try {
        const maxSide = 320;
        const scale = Math.min(1, maxSide / Math.max(img.width || 1, img.height || 1));
        const w = Math.max(1, Math.round(img.width * scale));
        const h = Math.max(1, Math.round(img.height * scale));
        const canvas = document.createElement("canvas");
        canvas.width = w;
        canvas.height = h;
        canvas.getContext("2d").drawImage(img, 0, 0, w, h);
        let thumb = canvas.toDataURL("image/jpeg", 0.72);
        if (thumb.length > 14500) thumb = canvas.toDataURL("image/jpeg", 0.45);
        if (thumb.length > 14500) thumb = null;
        resolve({ thumb, width: img.width, height: img.height });
      } catch {
        resolve({ thumb: null, width: null, height: null });
      } finally {
        URL.revokeObjectURL(url);
      }
    };
    img.onerror = () => {
      URL.revokeObjectURL(url);
      resolve({ thumb: null, width: null, height: null });
    };
    img.src = url;
  });
}

export function createAttachmentsController(ctx) {
  let maxFileSizeMb = 10;
  let chunkSize = 8192;
  let pendingAckResolve = null;
  let uploadQueue = [];
  let activeUpload = null;
  let previewFiles = [];
  const signedUrlCache = new Map(); // file_id -> {url, exp}

  // Lightbox state
  let lbItems = [];
  let lbIndex = 0;

  async function loadLimits() {
    try {
      const r = await fetch(ctx.apiUrl("/api/limits"));
      if (r.ok) {
        const d = await r.json();
        if (d.max_file_size_mb) maxFileSizeMb = Number(d.max_file_size_mb);
        if (d.chunk_size) chunkSize = Number(d.chunk_size);
      }
    } catch {}
  }

  async function getSignedFileUrl(fileId, forceDownload = false) {
    const now = Math.floor(Date.now() / 1000);
    const cached = signedUrlCache.get(fileId);
    let url = cached && cached.exp - 10 > now ? cached.url : null;
    if (!url) {
      const r = await ctx.apiFetch(`/api/files/${encodeURIComponent(fileId)}/url`, { method: "POST" });
      if (!r.ok) return null;
      const d = await r.json();
      url = ctx.apiUrl(d.url);
      signedUrlCache.set(fileId, { url, exp: Number(d.expires_at || now + 50) });
    }
    return forceDownload ? `${url}&download=1` : url;
  }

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

  function handleFileAck(msg) {
    if (pendingAckResolve) {
      const fn = pendingAckResolve;
      pendingAckResolve = null;
      fn(msg);
    }
  }

  function validateFile(file) {
    const maxBytes = maxFileSizeMb * 1024 * 1024;
    if (file.size > maxBytes) {
      return `Too large (${formatBytes(file.size)}, max ${maxFileSizeMb} MB).`;
    }
    const ext = fileExt(file.name);
    if (BLOCKED_EXTS.has(ext)) {
      return `Unsupported file type (${ext}).`;
    }
    return null;
  }

  function openPreviewModal(fileList) {
    const convId = ctx.getActiveConvId();
    if (convId === null) {
      ctx.toast("Open a conversation first.", "info");
      return;
    }
    const incoming = Array.from(fileList || []).slice(0, MAX_MULTI_FILES);
    if (!incoming.length) return;
    if ((fileList || []).length > MAX_MULTI_FILES) {
      ctx.toast(`Selected first ${MAX_MULTI_FILES} files (max ${MAX_MULTI_FILES}).`, "warning");
    }
    previewFiles = incoming.map((file) => ({
      file,
      kind: detectFileKind(file),
      error: validateFile(file),
      previewUrl: (file.type || "").startsWith("image/") || (file.type || "").startsWith("video/")
        ? URL.createObjectURL(file)
        : null,
    }));
    const capInp = document.getElementById("att-preview-caption");
    if (capInp) capInp.value = "";
    renderPreviewModal();
    document.getElementById("att-preview-modal").hidden = false;
  }

  function closePreviewModal() {
    for (const item of previewFiles) {
      if (item.previewUrl) URL.revokeObjectURL(item.previewUrl);
    }
    previewFiles = [];
    const modal = document.getElementById("att-preview-modal");
    if (modal) modal.hidden = true;
  }

  function renderPreviewModal() {
    const listEl = document.getElementById("att-preview-list");
    const sendBtn = document.getElementById("att-preview-send");
    if (!listEl || !sendBtn) return;
    listEl.replaceChildren();

    let validCount = 0;
    previewFiles.forEach((item, idx) => {
      if (!item.error) validCount += 1;
      const row = document.createElement("div");
      row.className = "att-preview-item";

      if (item.kind === "image" && item.previewUrl) {
        const img = document.createElement("img");
        img.className = "att-preview-thumb";
        img.src = item.previewUrl;
        img.alt = item.file.name;
        row.appendChild(img);
      } else if (item.kind === "video" && item.previewUrl) {
        const vid = document.createElement("video");
        vid.className = "att-preview-thumb";
        vid.src = item.previewUrl;
        vid.muted = true;
        row.appendChild(vid);
      } else {
        const iconBox = document.createElement("div");
        iconBox.className = "att-preview-thumb";
        iconBox.appendChild(fileTypeIcon(fileExt(item.file.name)));
        row.appendChild(iconBox);
      }

      const meta = document.createElement("div");
      meta.className = "att-preview-meta";
      const nm = document.createElement("div");
      nm.className = "att-preview-name";
      nm.textContent = item.file.name;
      const sub = document.createElement("div");
      sub.className = "att-preview-sub";
      sub.textContent = `${formatBytes(item.file.size)} · ${item.kind}`;
      meta.append(nm, sub);
      if (item.error) {
        const err = document.createElement("div");
        err.className = "att-preview-err";
        err.textContent = item.error;
        meta.appendChild(err);
      }

      const rm = document.createElement("button");
      rm.type = "button";
      rm.className = "btn btn-ghost";
      rm.textContent = "✕";
      rm.setAttribute("aria-label", "Remove file");
      rm.onclick = () => {
        if (item.previewUrl) URL.revokeObjectURL(item.previewUrl);
        previewFiles.splice(idx, 1);
        if (!previewFiles.length) closePreviewModal();
        else renderPreviewModal();
      };

      row.append(meta, rm);
      listEl.appendChild(row);
    });

    sendBtn.disabled = validCount === 0;
    sendBtn.textContent = validCount > 1 ? `Send ${validCount} files` : "Send";
  }

  function enqueueUpload({ convId, file, kind, caption = "", duration = null }) {
    const user = ctx.getCurrentUser();
    if (!user || convId === null) return;
    const cmid = `att-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const replyTarget = ctx.getReplyTarget();
    const replyId = replyTarget ? replyTarget.id : null;
    if (replyTarget) ctx.clearReplyTarget();

    const ws = ctx.getWs();
    const isOnline = Boolean(ws && ws.readyState === WebSocket.OPEN);

    const job = {
      cmid,
      convId,
      file,
      kind: kind || detectFileKind(file),
      caption,
      duration,
      replyId,
      cancelled: false,
      state: isOnline ? "queued" : "offline", // queued | uploading | offline | failed | done
      percent: 0,
      chunkDone: 0,
      chunkTotal: Math.max(1, Math.ceil(file.size / chunkSize)),
      retries: 0,
      error: "",
    };

    const optMsg = {
      id: null,
      conversation_id: convId,
      sender_id: user.id,
      sender_username: user.username,
      sender_display_name: user.display_name,
      client_msg_id: cmid,
      kind: "file",
      text: caption,
      ts: Math.floor(Date.now() / 1000),
      tick: "pending",
      _upload: job,
      attachment: {
        file_id: null,
        name: file.name,
        size: file.size,
        mime: file.type || "application/octet-stream",
        kind: job.kind,
        duration,
      },
    };

    const list = ctx.getConvMessages().get(convId) || [];
    list.push(optMsg);
    ctx.getConvMessages().set(convId, list);
    if (ctx.getActiveConvId() === convId) ctx.renderMessages(convId);

    uploadQueue.push(job);
    processQueue();
  }

  function cancelUploadJob(job) {
    job.cancelled = true;
    const ws = ctx.getWs();
    if (activeUpload === job && ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: "cmd", name: "file_cancel" }));
    }
    uploadQueue = uploadQueue.filter((j) => j !== job);
    const list = ctx.getConvMessages().get(job.convId) || [];
    ctx.getConvMessages().set(job.convId, list.filter((m) => m.client_msg_id !== job.cmid));
    if (ctx.getActiveConvId() === job.convId) ctx.renderMessages(job.convId);
    ctx.toast(`Cancelled ${job.file.name}`, "info");
  }

  function retryUploadJob(job) {
    job.cancelled = false;
    job.state = "queued";
    job.error = "";
    job.percent = 0;
    job.chunkDone = 0;
    job.retries = 0;
    if (!uploadQueue.includes(job)) uploadQueue.push(job);
    if (ctx.getActiveConvId() === job.convId) ctx.renderMessages(job.convId);
    processQueue();
  }

  function onWsReady() {
    for (const job of uploadQueue) {
      if (job.state === "offline") job.state = "queued";
    }
    if (ctx.getActiveConvId() !== null) ctx.renderMessages(ctx.getActiveConvId());
    processQueue();
  }

  async function processQueue() {
    if (activeUpload) return;
    const ws = ctx.getWs();
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      for (const job of uploadQueue) {
        if (job.state === "queued") job.state = "offline";
      }
      if (ctx.getActiveConvId() !== null) ctx.renderMessages(ctx.getActiveConvId());
      return;
    }

    const next = uploadQueue.find((j) => !j.cancelled && (j.state === "queued" || j.state === "offline"));
    if (!next) return;
    activeUpload = next;
    try {
      await runSingleUpload(next);
    } finally {
      activeUpload = null;
      uploadQueue = uploadQueue.filter((j) => j !== next || j.state === "offline");
      processQueue();
    }
  }

  async function runSingleUpload(job) {
    const ws = ctx.getWs();
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      job.state = "offline";
      if (ctx.getActiveConvId() === job.convId) ctx.renderMessages(job.convId);
      return;
    }
    job.state = "uploading";
    if (ctx.getActiveConvId() === job.convId) ctx.renderMessages(job.convId);

    let thumb = null;
    let width = null;
    let height = null;
    if (job.kind === "image") {
      const tRes = await generateImageThumb(job.file);
      thumb = tRes.thumb;
      width = tRes.width;
      height = tRes.height;
    }

    const buf = await job.file.arrayBuffer();
    const bytes = new Uint8Array(buf);
    const total = Math.max(1, Math.ceil(bytes.length / chunkSize));
    job.chunkTotal = total;

    let sha256 = "";
    if (window.crypto && window.crypto.subtle) {
      const digest = await crypto.subtle.digest("SHA-256", buf);
      sha256 = Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, "0")).join("");
    } else {
      ctx.toast("SHA-256 verification unavailable (requires HTTPS or localhost).", "warning");
    }

    if (job.cancelled) return;
    const startP = waitForAck(-1, 3000);
    ws.send(JSON.stringify({
      type: "file_start",
      conversation_id: job.convId,
      name: job.file.name,
      size: bytes.length,
      chunk_size: chunkSize,
      mime: job.file.type || "application/octet-stream",
      kind: job.kind,
      duration: job.duration,
      width,
      height,
      thumb,
      caption: job.caption,
      client_msg_id: job.cmid,
      reply_to: job.replyId,
    }));
    const startAck = await startP;
    if (!startAck || !startAck.ok) {
      job.state = "failed";
      job.error = "Upload rejected by server";
      if (ctx.getActiveConvId() === job.convId) ctx.renderMessages(job.convId);
      return;
    }

    for (let seq = 0; seq < total; seq++) {
      if (job.cancelled) return;
      const curWs = ctx.getWs();
      if (!curWs || curWs.readyState !== WebSocket.OPEN) {
        job.state = "offline";
        if (ctx.getActiveConvId() === job.convId) ctx.renderMessages(job.convId);
        return;
      }
      const slice = bytes.subarray(seq * chunkSize, (seq + 1) * chunkSize);
      const crc = crc32Bytes(slice);
      const b64 = bytesToB64(slice);
      let ok = false;
      for (let attempt = 0; attempt < 4; attempt++) {
        if (job.cancelled) return;
        const p = waitForAck(seq, 2000);
        curWs.send(JSON.stringify({ type: "file_chunk", seq, data: b64, crc }));
        const ack = await p;
        if (ack && ack.ok) {
          ok = true;
          break;
        }
        job.retries += 1;
      }
      if (!ok) {
        job.state = "failed";
        job.error = `Chunk ${seq + 1} failed after retries`;
        if (ctx.getActiveConvId() === job.convId) ctx.renderMessages(job.convId);
        return;
      }
      job.chunkDone = seq + 1;
      job.percent = Math.round(((seq + 1) / total) * 100);
      if (ctx.getActiveConvId() === job.convId) ctx.renderMessages(job.convId);
    }

    if (job.cancelled) return;
    ws.send(JSON.stringify({ type: "file_end", sha256 }));
    job.state = "done";
  }

  // Lightbox
  function openLightbox(convId, fileId) {
    const msgs = ctx.getConvMessages().get(convId) || [];
    lbItems = msgs
      .filter((m) => !m.deleted && m.kind === "file" && m.attachment && (m.attachment.kind === "image" || m.attachment.kind === "video"))
      .map((m) => m.attachment);
    lbIndex = Math.max(0, lbItems.findIndex((a) => a.file_id === fileId));
    if (!lbItems.length) return;
    document.getElementById("lightbox-modal").hidden = false;
    renderLightboxSlide();
  }

  async function renderLightboxSlide() {
    const item = lbItems[lbIndex];
    if (!item) return;
    const stage = document.getElementById("lightbox-stage");
    const title = document.getElementById("lightbox-title");
    const dlBtn = document.getElementById("lightbox-download");
    const prevBtn = document.getElementById("lightbox-prev");
    const nextBtn = document.getElementById("lightbox-next");
    title.textContent = `${item.name} (${formatBytes(item.size)})`;
    prevBtn.hidden = lbItems.length <= 1;
    nextBtn.hidden = lbItems.length <= 1;
    stage.replaceChildren();

    const loading = document.createElement("div");
    loading.className = "muted";
    loading.textContent = "Loading...";
    stage.appendChild(loading);

    const url = await getSignedFileUrl(item.file_id, false);
    if (!url) {
      loading.textContent = "Could not load media.";
      return;
    }
    stage.replaceChildren();
    if (item.kind === "image") {
      const img = document.createElement("img");
      img.className = "lightbox-img";
      img.src = url;
      img.alt = item.name;
      img.onclick = () => img.classList.toggle("zoomed");
      stage.appendChild(img);
    } else {
      const vid = document.createElement("video");
      vid.className = "lightbox-video";
      vid.src = url;
      vid.controls = true;
      vid.autoplay = true;
      stage.appendChild(vid);
    }
    dlBtn.onclick = async () => {
      const dlUrl = await getSignedFileUrl(item.file_id, true);
      if (dlUrl) window.open(dlUrl, "_blank", "noopener");
    };
  }

  function closeLightbox() {
    const modal = document.getElementById("lightbox-modal");
    if (modal && !modal.hidden) {
      document.getElementById("lightbox-stage").replaceChildren();
      modal.hidden = true;
    }
  }

  function renderAttachmentBubble(row, msg, convId) {
    // 1. Uploading / queued / failed state
    if (msg._upload && msg._upload.state !== "done") {
      const job = msg._upload;
      const box = document.createElement("div");
      box.className = "att-upload-box";

      const ringWrap = document.createElement("div");
      ringWrap.className = "att-ring-wrap";
      const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      svg.setAttribute("class", "att-ring-svg");
      svg.setAttribute("viewBox", "0 0 40 40");
      const bg = document.createElementNS("http://www.w3.org/2000/svg", "circle");
      bg.setAttribute("class", "att-ring-bg");
      bg.setAttribute("cx", "20"); bg.setAttribute("cy", "20"); bg.setAttribute("r", "16");
      const fg = document.createElementNS("http://www.w3.org/2000/svg", "circle");
      fg.setAttribute("class", "att-ring-fg");
      fg.setAttribute("cx", "20"); fg.setAttribute("cy", "20"); fg.setAttribute("r", "16");
      const circ = 2 * Math.PI * 16;
      fg.setAttribute("stroke-dasharray", String(circ));
      fg.setAttribute("stroke-dashoffset", String(circ * (1 - job.percent / 100)));
      svg.append(bg, fg);
      const pct = document.createElement("div");
      pct.className = "att-ring-pct";
      pct.textContent = job.state === "offline" ? "…" : `${job.percent}%`;
      ringWrap.append(svg, pct);

      const info = document.createElement("div");
      info.className = "att-upload-info";
      const title = document.createElement("div");
      title.className = "att-upload-title";
      title.textContent = job.file.name;
      const sub = document.createElement("div");
      sub.className = "att-upload-sub";
      if (job.state === "offline") {
        sub.textContent = "Waiting for network…";
      } else if (job.state === "failed") {
        sub.textContent = job.error || "Upload failed";
      } else {
        sub.textContent = `Chunk ${job.chunkDone}/${job.chunkTotal} · retries ${job.retries}`;
      }
      info.append(title, sub);
      box.append(ringWrap, info);

      if (job.state === "failed") {
        const retryBtn = document.createElement("button");
        retryBtn.type = "button";
        retryBtn.className = "att-retry-btn";
        retryBtn.textContent = "Retry";
        retryBtn.onclick = () => retryUploadJob(job);
        box.appendChild(retryBtn);
      } else {
        const cancelBtn = document.createElement("button");
        cancelBtn.type = "button";
        cancelBtn.className = "att-cancel-btn";
        cancelBtn.textContent = "✕";
        cancelBtn.setAttribute("aria-label", "Cancel upload");
        cancelBtn.onclick = () => cancelUploadJob(job);
        box.appendChild(cancelBtn);
      }

      row.appendChild(box);
      return;
    }

    const att = msg.attachment;
    if (!att) {
      const body = document.createElement("div");
      body.textContent = msg.text || "";
      row.appendChild(body);
      return;
    }

    // 2. Image bubble
    if (att.kind === "image") {
      const wrap = document.createElement("div");
      wrap.className = "att-media-wrap";
      const img = document.createElement("img");
      img.className = "att-media-img";
      img.alt = att.name || "Image";
      if (att.width && att.height) {
        img.style.aspectRatio = `${att.width} / ${att.height}`;
      }
      if (att.thumb) {
        img.src = att.thumb;
      } else if (att.file_id) {
        getSignedFileUrl(att.file_id).then((u) => { if (u) img.src = u; });
      }
      wrap.appendChild(img);
      wrap.onclick = () => att.file_id && openLightbox(convId, att.file_id);
      row.appendChild(wrap);
      if (msg.text) {
        const cap = document.createElement("div");
        cap.className = "att-caption";
        cap.textContent = msg.text;
        row.appendChild(cap);
      }
      return;
    }

    // 3. Video bubble
    if (att.kind === "video") {
      const wrap = document.createElement("div");
      wrap.className = "att-media-wrap att-video-poster";
      const play = document.createElement("div");
      play.className = "att-video-play";
      play.appendChild(makeSvg("M5 3l14 9-14 9V3z", 20));
      const lbl = document.createElement("div");
      lbl.className = "muted";
      lbl.style.cssText = "position:absolute;bottom:6px;left:8px;font-size:11px;color:#e2e8f0;";
      lbl.textContent = `${att.name} · ${formatBytes(att.size)}`;
      wrap.append(play, lbl);
      wrap.onclick = () => att.file_id && openLightbox(convId, att.file_id);
      row.appendChild(wrap);
      if (msg.text) {
        const cap = document.createElement("div");
        cap.className = "att-caption";
        cap.textContent = msg.text;
        row.appendChild(cap);
      }
      return;
    }

    // 4. Generic file / audio card
    const card = document.createElement("div");
    card.className = "att-file-card";
    const icon = document.createElement("div");
    icon.className = "att-file-icon";
    icon.appendChild(fileTypeIcon(fileExt(att.name)));

    const info = document.createElement("div");
    info.className = "att-file-info";
    const nm = document.createElement("div");
    nm.className = "att-file-name";
    nm.textContent = att.name || "file";
    const sz = document.createElement("div");
    sz.className = "att-file-size";
    sz.textContent = formatBytes(att.size);
    info.append(nm, sz);

    const dlBtn = document.createElement("button");
    dlBtn.type = "button";
    dlBtn.className = "btn";
    dlBtn.textContent = "Download";
    dlBtn.onclick = async () => {
      if (!att.file_id) return;
      dlBtn.disabled = true;
      dlBtn.textContent = "…";
      try {
        const url = await getSignedFileUrl(att.file_id, true);
        if (url) {
          const a = document.createElement("a");
          a.href = url;
          a.download = att.name || "download";
          document.body.appendChild(a);
          a.click();
          a.remove();
        } else {
          ctx.toast("File unavailable.", "error");
        }
      } finally {
        dlBtn.disabled = false;
        dlBtn.textContent = "Download";
      }
    };
    card.append(icon, info, dlBtn);
    row.appendChild(card);

    if (msg.text) {
      const cap = document.createElement("div");
      cap.className = "att-caption";
      cap.textContent = msg.text;
      row.appendChild(cap);
    }
  }

  // "Media, files and links" section for Contact & Group info drawers
  function renderMediaDrawerSection(parentEl, convId) {
    const sec = document.createElement("div");
    sec.className = "media-drawer-section";
    const h = document.createElement("strong");
    h.textContent = "Media, files and links";
    const tabs = document.createElement("div");
    tabs.className = "media-tabs";
    const content = document.createElement("div");
    content.className = "stack-xs";

    const tabDefs = [
      { key: "media", label: "Media" },
      { key: "files", label: "Files" },
      { key: "links", label: "Links" },
    ];
    let activeTab = "media";

    async function loadTab(kind) {
      activeTab = kind;
      tabs.querySelectorAll("button").forEach((b) => {
        b.classList.toggle("active", b.dataset.mtab === kind);
      });
      content.replaceChildren();
      const loading = document.createElement("div");
      loading.className = "muted";
      loading.textContent = "Loading...";
      content.appendChild(loading);

      const r = await ctx.apiFetch(`/api/conversations/${convId}/media?kind=${encodeURIComponent(kind)}&limit=30`);
      content.replaceChildren();
      if (!r.ok) {
        const err = document.createElement("div");
        err.className = "muted";
        err.textContent = "Could not load items.";
        content.appendChild(err);
        return;
      }
      const items = await r.json();
      if (!items.length) {
        const empty = document.createElement("div");
        empty.className = "muted";
        empty.style.fontSize = "12px";
        empty.textContent = `No ${kind} shared yet.`;
        content.appendChild(empty);
        return;
      }
      if (kind === "media") {
        const grid = document.createElement("div");
        grid.className = "media-grid";
        for (const it of items) {
          const att = it.attachment;
          if (!att) continue;
          const cell = document.createElement("div");
          cell.className = "media-grid-item";
          if (att.kind === "image") {
            const img = document.createElement("img");
            img.alt = att.name || "Media";
            if (att.thumb) img.src = att.thumb;
            else getSignedFileUrl(att.file_id).then((u) => { if (u) img.src = u; });
            cell.appendChild(img);
          } else {
            cell.style.cssText = "display:flex;align-items:center;justify-content:center;color:var(--text);";
            cell.appendChild(makeSvg("M5 3l14 9-14 9V3z", 22));
          }
          cell.onclick = () => openLightbox(convId, att.file_id);
          grid.appendChild(cell);
        }
        content.appendChild(grid);
      } else if (kind === "files") {
        for (const it of items) {
          const att = it.attachment;
          if (!att) continue;
          const rEl = document.createElement("div");
          rEl.className = "media-list-row";
          const nm = document.createElement("span");
          nm.style.cssText = "flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;";
          nm.textContent = `${att.name} (${formatBytes(att.size)})`;
          const b = document.createElement("button");
          b.type = "button";
          b.className = "btn";
          b.textContent = "Get";
          b.onclick = async () => {
            const u = await getSignedFileUrl(att.file_id, true);
            if (u) window.open(u, "_blank", "noopener");
          };
          rEl.append(nm, b);
          content.appendChild(rEl);
        }
      } else {
        for (const it of items) {
          const rEl = document.createElement("div");
          rEl.className = "media-list-row";
          const match = String(it.text || "").match(/https?:\/\/[^\s]+/);
          const urlStr = match ? match[0] : it.text;
          const a = document.createElement("a");
          a.href = urlStr;
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          a.style.cssText = "flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--accent,#6366f1);";
          a.textContent = urlStr;
          rEl.appendChild(a);
          content.appendChild(rEl);
        }
      }
    }

    for (const t of tabDefs) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = `chip ${t.key === activeTab ? "active" : ""}`;
      b.dataset.mtab = t.key;
      b.textContent = t.label;
      b.onclick = () => loadTab(t.key);
      tabs.appendChild(b);
    }

    sec.append(h, tabs, content);
    parentEl.appendChild(sec);
    loadTab("media");
  }

  function init() {
    loadLimits();

    // Attach popover menu
    const attachBtn = document.getElementById("conv-attach-btn");
    const attachMenu = document.getElementById("conv-attach-menu");
    const mediaInp = document.getElementById("att-input-media");
    const docInp = document.getElementById("att-input-doc");
    const camInp = document.getElementById("att-input-camera");

    if (attachBtn && attachMenu) {
      attachBtn.onclick = (e) => {
        e.stopPropagation();
        attachMenu.hidden = !attachMenu.hidden;
      };
      attachMenu.querySelector('[data-att="media"]').onclick = () => {
        attachMenu.hidden = true;
        mediaInp.click();
      };
      attachMenu.querySelector('[data-att="doc"]').onclick = () => {
        attachMenu.hidden = true;
        docInp.click();
      };
      attachMenu.querySelector('[data-att="camera"]').onclick = () => {
        attachMenu.hidden = true;
        camInp.click();
      };
      document.addEventListener("click", (e) => {
        if (!attachMenu.hidden && !attachMenu.contains(e.target) && e.target !== attachBtn) {
          attachMenu.hidden = true;
        }
      });
    }

    for (const inp of [mediaInp, docInp, camInp]) {
      if (!inp) continue;
      inp.onchange = () => {
        if (inp.files && inp.files.length) openPreviewModal(inp.files);
        inp.value = "";
      };
    }

    // Preview modal buttons
    const prevClose = document.getElementById("att-preview-close");
    const prevSend = document.getElementById("att-preview-send");
    if (prevClose) prevClose.onclick = closePreviewModal;
    if (prevSend) {
      prevSend.onclick = () => {
        const convId = ctx.getActiveConvId();
        const cap = (document.getElementById("att-preview-caption")?.value || "").trim();
        const valid = previewFiles.filter((p) => !p.error);
        valid.forEach((item, idx) => {
          enqueueUpload({
            convId,
            file: item.file,
            kind: item.kind,
            caption: idx === 0 ? cap : "",
          });
        });
        closePreviewModal();
      };
    }

    // Drag & Drop on #conv-view
    const convView = document.getElementById("conv-view");
    const dropOverlay = document.getElementById("conv-drop-overlay");
    let dragDepth = 0;
    if (convView && dropOverlay) {
      convView.addEventListener("dragenter", (e) => {
        e.preventDefault();
        dragDepth += 1;
        dropOverlay.hidden = false;
      });
      convView.addEventListener("dragover", (e) => e.preventDefault());
      convView.addEventListener("dragleave", () => {
        dragDepth = Math.max(0, dragDepth - 1);
        if (dragDepth === 0) dropOverlay.hidden = true;
      });
      convView.addEventListener("drop", (e) => {
        e.preventDefault();
        dragDepth = 0;
        dropOverlay.hidden = true;
        if (e.dataTransfer?.files?.length) openPreviewModal(e.dataTransfer.files);
      });
    }

    // Clipboard image paste
    const convInput = document.getElementById("conv-input");
    if (convInput) {
      convInput.addEventListener("paste", (e) => {
        const items = e.clipboardData?.items;
        if (!items) return;
        const pastedImages = [];
        for (const it of items) {
          if (it.kind === "file" && it.type.startsWith("image/")) {
            const f = it.getAsFile();
            if (f) pastedImages.push(f);
          }
        }
        if (pastedImages.length) {
          e.preventDefault();
          openPreviewModal(pastedImages);
        }
      });
    }

    // Lightbox controls & keyboard navigation
    const lbClose = document.getElementById("lightbox-close");
    const lbPrev = document.getElementById("lightbox-prev");
    const lbNext = document.getElementById("lightbox-next");
    if (lbClose) lbClose.onclick = closeLightbox;
    if (lbPrev) lbPrev.onclick = () => { lbIndex = (lbIndex - 1 + lbItems.length) % lbItems.length; renderLightboxSlide(); };
    if (lbNext) lbNext.onclick = () => { lbIndex = (lbIndex + 1) % lbItems.length; renderLightboxSlide(); };

    document.addEventListener("keydown", (e) => {
      const lb = document.getElementById("lightbox-modal");
      if (!lb || lb.hidden) return;
      if (e.key === "Escape") closeLightbox();
      else if (e.key === "ArrowLeft" && lbItems.length > 1) {
        lbIndex = (lbIndex - 1 + lbItems.length) % lbItems.length;
        renderLightboxSlide();
      } else if (e.key === "ArrowRight" && lbItems.length > 1) {
        lbIndex = (lbIndex + 1) % lbItems.length;
        renderLightboxSlide();
      }
    });
  }

  return {
    init,
    handleFileAck,
    onWsReady,
    renderAttachmentBubble,
    renderMediaDrawerSection,
    enqueueUpload,
    getSignedFileUrl,
    closeLightbox,
  };
}
