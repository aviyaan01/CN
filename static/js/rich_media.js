/**
 * Step 5: Rich Media & Expressive Tools module for NetChat.
 * - Curated SVG Sticker Packs (borderless render)
 * - GIF Search Picker (GIPHY/Tenor proxy with built-in animated fallback)
 * - OpenGraph Link Preview cards (SSRF-safe backend endpoint + cache)
 * - Interactive Group Polls (create + vote + live poll:updated)
 * - Location Sharing (Geolocation API + manual fallback + static map card)
 * - Pre-Send HTML5 Canvas Image Editor (crop, freehand draw, text overlay, reset)
 * - Client-side HD toggle & Canvas compression
 * - Multi-photo Messenger grid (1, 2, 3 asymmetric, 4+ 2x2 with +N overlay)
 * - Shared Albums tab inside Media, Files & Albums drawer
 *
 * Security: Zero unsafe innerHTML with raw user strings.
 */

const SVG_NS = "http://www.w3.org/2000/svg";

function svgEl(tag, attrs = {}) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
  return el;
}

const STICKER_DEFS = [
  // Pack: Reactions
  { id: "rx-heart", pack: "Reactions", label: "Big Love", bg: "#ff4d6d", emoji: "💖", text: "LOVE!" },
  { id: "rx-wow", pack: "Reactions", label: "Whoa!", bg: "#7c3aed", emoji: "🤩", text: "WOW!" },
  { id: "rx-haha", pack: "Reactions", label: "Haha", bg: "#f59e0b", emoji: "😂", text: "HAHA" },
  { id: "rx-thumbs", pack: "Reactions", label: "Approved", bg: "#0084ff", emoji: "👍", text: "NICE!" },
  // Pack: Cute Cats
  { id: "cat-hi", pack: "Cute Cats", label: "Meow Hi", bg: "#ec4899", emoji: "😺", text: "HI!" },
  { id: "cat-love", pack: "Cute Cats", label: "Heart Cat", bg: "#f43f5e", emoji: "😻", text: "PURR" },
  { id: "cat-lol", pack: "Cute Cats", label: "Laughing Cat", bg: "#fb923c", emoji: "😹", text: "MEOW!" },
  { id: "cat-kiss", pack: "Cute Cats", label: "Kiss Cat", bg: "#a855f7", emoji: "😽", text: "XOXO" },
  // Pack: Dev Vibes
  { id: "dev-ship", pack: "Dev Vibes", label: "Ship It", bg: "#0ea5e9", emoji: "🚀", text: "SHIP IT" },
  { id: "dev-coffee", pack: "Dev Vibes", label: "Coffee Time", bg: "#334155", emoji: "☕", text: "DEBUG" },
  { id: "dev-fire", pack: "Dev Vibes", label: "Hotfix", bg: "#ef4444", emoji: "🔥", text: "LGTM!" },
  { id: "dev-bug", pack: "Dev Vibes", label: "Bug Squashed", bg: "#10b981", emoji: "🐛", text: "FIXED" },
];

const STICKER_MAP = new Map(STICKER_DEFS.map((s) => [s.id, s]));

function buildStickerSvg(def) {
  const s = def || STICKER_DEFS[0];
  const svg = svgEl("svg", { viewBox: "0 0 128 128", role: "img", "aria-label": s.label });
  svg.appendChild(svgEl("rect", { x: 8, y: 8, width: 112, height: 112, rx: 32, fill: s.bg, stroke: "#ffffff", "stroke-width": 4 }));
  const em = svgEl("text", { x: 64, y: 68, "font-size": 52, "text-anchor": "middle" });
  em.textContent = s.emoji;
  const lbl = svgEl("text", {
    x: 64,
    y: 102,
    "font-family": "system-ui, sans-serif",
    "font-weight": "900",
    "font-size": "16",
    fill: "#ffffff",
    "text-anchor": "middle",
    "letter-spacing": "1.2",
  });
  lbl.textContent = s.text;
  svg.append(em, lbl);
  return svg;
}

export function extractFirstUrl(text) {
  if (!text || typeof text !== "string") return null;
  const m = text.match(/https?:\/\/[^\s<>"']+/i);
  if (!m) return null;
  return m[0].replace(/[).,!?]+$/, "");
}

function isSafeHttpUrl(url) {
  const s = String(url || "").trim();
  return s.startsWith("https://") || s.startsWith("http://") || s.startsWith("/api/gifs/builtin/") || s.startsWith("/static/");
}

export async function compressImageIfNeeded(file, isHd = false) {
  if (isHd || !file) return file;
  const mime = (file.type || "").toLowerCase();
  if (!mime.startsWith("image/") || mime === "image/gif" || mime === "image/svg+xml") return file;
  return new Promise((resolve) => {
    const img = new Image();
    const objUrl = URL.createObjectURL(file);
    img.onload = () => {
      try {
        const maxEdge = 1600;
        const scale = Math.min(1, maxEdge / Math.max(img.width || 1, img.height || 1));
        const w = Math.max(1, Math.round(img.width * scale));
        const h = Math.max(1, Math.round(img.height * scale));
        const canvas = document.createElement("canvas");
        canvas.width = w;
        canvas.height = h;
        canvas.getContext("2d").drawImage(img, 0, 0, w, h);
        canvas.toBlob(
          (blob) => {
            if (!blob || (scale === 1 && blob.size >= file.size)) {
              resolve(file);
              return;
            }
            const outName = file.name.replace(/\.(png|webp|jpeg|jpg)$/i, "") + ".jpg";
            resolve(new File([blob], outName, { type: "image/jpeg" }));
          },
          "image/jpeg",
          0.8
        );
      } catch {
        resolve(file);
      } finally {
        URL.revokeObjectURL(objUrl);
      }
    };
    img.onerror = () => {
      URL.revokeObjectURL(objUrl);
      resolve(file);
    };
    img.src = objUrl;
  });
}

export function createRichMediaController(deps) {
  const {
    apiFetch,
    toast,
    getActiveConvId,
    getCurrentUser,
    sendRichMessage,
    applyAvatarEl,
    updatePollInState,
  } = deps;

  const previewCache = new Map(); // url -> previewObj | null
  let gifDebounceTimer = null;

  // --- Link Previews ---
  async function fetchPreviewCached(url) {
    if (previewCache.has(url)) return previewCache.get(url);
    previewCache.set(url, null); // prevent duplicate simultaneous fetches
    try {
      const r = await apiFetch("/v1/links/preview", {
        method: "POST",
        body: JSON.stringify({ url }),
      });
      if (!r.ok) return null;
      const data = await r.json();
      previewCache.set(url, data);
      return data;
    } catch {
      return null;
    }
  }

  function maybeAttachLinkPreview(container, text) {
    const url = extractFirstUrl(text);
    if (!url) return;
    const renderCard = (p) => {
      if (!p || !isSafeHttpUrl(p.url)) return;
      if (container.querySelector(".link-preview-card")) return;
      const a = document.createElement("a");
      a.className = "link-preview-card";
      a.href = p.url;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      if (p.image_url && isSafeHttpUrl(p.image_url)) {
        const img = document.createElement("img");
        img.className = "link-preview-img";
        img.src = p.image_url;
        img.alt = p.title || p.domain || "Preview";
        img.loading = "lazy";
        img.onerror = () => img.remove();
        a.appendChild(img);
      }
      const body = document.createElement("div");
      body.className = "link-preview-body";
      const dom = document.createElement("div");
      dom.className = "link-preview-domain";
      dom.textContent = p.domain || "";
      const title = document.createElement("div");
      title.className = "link-preview-title";
      title.textContent = p.title || p.url;
      body.append(dom, title);
      if (p.description) {
        const desc = document.createElement("div");
        desc.className = "link-preview-desc";
        desc.textContent = p.description;
        body.appendChild(desc);
      }
      a.appendChild(body);
      container.appendChild(a);
    };

    if (previewCache.has(url)) {
      const existing = previewCache.get(url);
      if (existing) renderCard(existing);
      return;
    }
    fetchPreviewCached(url).then((p) => {
      if (p && container.isConnected) renderCard(p);
    });
  }

  // --- Stickers ---
  function renderStickerBubble(row, msg) {
    const sid = msg.metadata?.sticker_id || "rx-heart";
    const def = STICKER_MAP.get(sid) || STICKER_DEFS[0];
    const wrap = document.createElement("div");
    wrap.className = "sticker-bubble";
    wrap.appendChild(buildStickerSvg(def));
    row.appendChild(wrap);
  }

  function renderStickerPicker(container, onSelect) {
    container.replaceChildren();
    const packs = ["Reactions", "Cute Cats", "Dev Vibes"];
    for (const pk of packs) {
      const h = document.createElement("div");
      h.className = "sticker-pack-title";
      h.textContent = pk;
      const grid = document.createElement("div");
      grid.className = "sticker-grid";
      for (const st of STICKER_DEFS.filter((s) => s.pack === pk)) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "sticker-pick-btn";
        btn.title = st.label;
        btn.appendChild(buildStickerSvg(st));
        btn.onclick = () => onSelect(st);
        grid.appendChild(btn);
      }
      container.append(h, grid);
    }
  }

  // --- GIFs ---
  function renderGifBubble(row, msg) {
    const meta = msg.metadata || {};
    const url = isSafeHttpUrl(meta.url) ? meta.url : "";
    if (!url) {
      const fallback = document.createElement("div");
      fallback.textContent = msg.text || "GIF";
      row.appendChild(fallback);
      return;
    }
    const wrap = document.createElement("div");
    wrap.className = "att-media-wrap gif-bubble";
    const img = document.createElement("img");
    img.src = url;
    img.alt = meta.title || "GIF";
    img.loading = "lazy";
    const badge = document.createElement("span");
    badge.className = "gif-badge";
    badge.textContent = "GIF";
    wrap.append(img, badge);
    row.appendChild(wrap);
  }

  function renderGifPicker(container, onSelect) {
    container.replaceChildren();
    const inp = document.createElement("input");
    inp.type = "search";
    inp.placeholder = "Search GIFs...";
    inp.style.width = "100%";
    const note = document.createElement("div");
    note.className = "muted";
    note.style.cssText = "font-size:10px;margin-top:4px;";
    const grid = document.createElement("div");
    grid.className = "gif-grid";
    container.append(inp, note, grid);

    async function doSearch(q) {
      grid.replaceChildren();
      const ld = document.createElement("div");
      ld.className = "muted";
      ld.style.fontSize = "12px";
      ld.textContent = "Loading GIFs...";
      grid.appendChild(ld);
      try {
        const r = await apiFetch(`/v1/gifs/search?q=${encodeURIComponent(q || "")}&limit=12`);
        if (!r.ok) {
          grid.replaceChildren();
          note.textContent = "Could not load GIFs.";
          return;
        }
        const data = await r.json();
        note.textContent = data.note || "";
        grid.replaceChildren();
        const items = data.items || [];
        if (!items.length) {
          const empty = document.createElement("div");
          empty.className = "muted";
          empty.style.fontSize = "12px";
          empty.textContent = "No matching GIFs.";
          grid.appendChild(empty);
          return;
        }
        for (const it of items) {
          const b = document.createElement("button");
          b.type = "button";
          b.className = "gif-pick-btn";
          b.title = it.title || "GIF";
          const img = document.createElement("img");
          const srcUrl = isSafeHttpUrl(it.preview_url) ? it.preview_url : (it.data_url || it.url);
          img.src = srcUrl;
          img.alt = it.title || "GIF";
          img.loading = "lazy";
          b.appendChild(img);
          b.onclick = () => onSelect(it);
          grid.appendChild(b);
        }
      } catch {
        grid.replaceChildren();
        note.textContent = "GIF search unavailable.";
      }
    }

    inp.oninput = () => {
      if (gifDebounceTimer) clearTimeout(gifDebounceTimer);
      gifDebounceTimer = setTimeout(() => doSearch(inp.value.trim()), 260);
    };
    doSearch("");
  }

  // --- Multi-Photo Responsive Grid ---
  function renderPhotoGridBubble(row, groupMsgs, convId, attCtrl) {
    const visibleCount = Math.min(4, groupMsgs.length);
    const grid = document.createElement("div");
    grid.className = `photo-grid count-${visibleCount}`;
    for (let i = 0; i < visibleCount; i++) {
      const m = groupMsgs[i];
      const att = m.attachment;
      const tile = document.createElement("div");
      tile.className = "photo-grid-tile";
      if (att.kind === "image") {
        const img = document.createElement("img");
        img.alt = att.name || "Photo";
        if (att.thumb) img.src = att.thumb;
        else if (att.file_id && attCtrl) {
          attCtrl.getSignedFileUrl(att.file_id).then((u) => { if (u) img.src = u; });
        }
        tile.appendChild(img);
      } else {
        const vidLbl = document.createElement("div");
        vidLbl.className = "photo-grid-video-icon";
        vidLbl.textContent = "▶";
        tile.appendChild(vidLbl);
      }
      if (att.is_hd) {
        const hd = document.createElement("span");
        hd.className = "att-hd-badge";
        hd.textContent = "HD";
        tile.appendChild(hd);
      }
      if (i === 3 && groupMsgs.length > 4) {
        const ov = document.createElement("div");
        ov.className = "photo-grid-more";
        ov.textContent = `+${groupMsgs.length - 4}`;
        tile.appendChild(ov);
      }
      tile.onclick = () => att.file_id && attCtrl?.openLightbox(convId, att.file_id);
      grid.appendChild(tile);
    }
    row.appendChild(grid);
    const cap = groupMsgs.find((gm) => gm.text)?.text;
    if (cap) {
      const cEl = document.createElement("div");
      cEl.className = "att-caption";
      cEl.textContent = cap;
      row.appendChild(cEl);
    }
  }

  // --- Group Polls ---
  function renderPollCard(row, msg) {
    const poll = msg.poll;
    if (!poll) {
      const p = document.createElement("div");
      p.textContent = msg.text || "Poll";
      row.appendChild(p);
      return;
    }
    const me = getCurrentUser();
    const mySet = new Set(
      (poll.my_option_ids || []).length
        ? poll.my_option_ids.map(Number)
        : (poll.options || [])
            .filter((o) => me && (o.voters || []).some((v) => Number(v.user_id) === Number(me.id)))
            .map((o) => Number(o.id))
    );

    const card = document.createElement("div");
    card.className = "poll-card";
    const q = document.createElement("div");
    q.className = "poll-question";
    q.textContent = `📊 ${poll.question}`;
    card.appendChild(q);

    for (const opt of poll.options || []) {
      const oid = Number(opt.id);
      const isSelected = mySet.has(oid);
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `poll-opt-btn ${isSelected ? "selected" : ""}`;
      const fill = document.createElement("span");
      fill.className = "poll-opt-fill";
      fill.style.width = `${opt.percentage || 0}%`;
      const lbl = document.createElement("span");
      lbl.className = "poll-opt-label";
      lbl.textContent = `${isSelected ? "✓ " : ""}${opt.label}`;
      const meta = document.createElement("span");
      meta.className = "poll-opt-meta";
      meta.textContent = `${opt.vote_count || 0} (${opt.percentage || 0}%)`;
      btn.append(fill, lbl, meta);
      btn.onclick = async () => {
        let nextIds = [];
        if (poll.allow_multiple) {
          const cur = new Set(mySet);
          if (cur.has(oid)) cur.delete(oid);
          else cur.add(oid);
          nextIds = Array.from(cur);
        } else {
          nextIds = isSelected ? [] : [oid];
        }
        const r = await apiFetch(`/v1/polls/${poll.id}/vote`, {
          method: "POST",
          body: JSON.stringify({ option_ids: nextIds }),
        });
        if (r.ok) {
          const d = await r.json();
          if (d.poll && updatePollInState) updatePollInState(d.poll);
        } else {
          const err = await r.json().catch(() => ({}));
          toast(err.detail || "Could not submit vote", "error");
        }
      };
      card.appendChild(btn);
    }

    const foot = document.createElement("div");
    foot.className = "poll-footer";
    const left = document.createElement("span");
    left.textContent = `${poll.total_voters || 0} voter${poll.total_voters === 1 ? "" : "s"} · ${poll.allow_multiple ? "Multiple choice" : "Single choice"}`;
    const votersWrap = document.createElement("div");
    votersWrap.style.cssText = "display:flex;gap:-4px;";
    const seenV = new Set();
    for (const opt of poll.options || []) {
      for (const v of opt.voters || []) {
        if (seenV.has(v.user_id) || seenV.size >= 4) continue;
        seenV.add(v.user_id);
        const av = document.createElement("span");
        av.className = "msg-seen-avatar";
        av.title = v.display_name || v.username;
        if (applyAvatarEl) applyAvatarEl(av, v);
        votersWrap.appendChild(av);
      }
    }
    foot.append(left, votersWrap);
    card.appendChild(foot);
    row.appendChild(card);
  }

  function openCreatePollModal() {
    const convId = getActiveConvId();
    if (!convId) { toast("Open a conversation first.", "info"); return; }
    const modal = document.getElementById("poll-create-modal");
    const qInp = document.getElementById("poll-question-input");
    const optsWrap = document.getElementById("poll-options-list");
    const multChk = document.getElementById("poll-allow-multiple");
    if (!modal || !qInp || !optsWrap) return;
    qInp.value = "";
    if (multChk) multChk.checked = false;
    optsWrap.replaceChildren();

    const addOptionRow = (placeholder) => {
      if (optsWrap.children.length >= 10) return;
      const inp = document.createElement("input");
      inp.type = "text";
      inp.maxLength = 100;
      inp.className = "poll-option-input";
      inp.placeholder = placeholder || `Option ${optsWrap.children.length + 1}`;
      optsWrap.appendChild(inp);
    };
    addOptionRow("Option 1");
    addOptionRow("Option 2");
    const addBtn = document.getElementById("poll-add-option-btn");
    if (addBtn) addBtn.onclick = () => addOptionRow();
    modal.hidden = false;
    qInp.focus();
  }

  // --- Location Sharing ---
  function renderLocationCard(row, msg) {
    const meta = msg.metadata || {};
    const lat = Number(meta.lat);
    const lng = Number(meta.lng);
    if (!Number.isFinite(lat) || !Number.isFinite(lng)) {
      const p = document.createElement("div");
      p.textContent = msg.text || "Shared location";
      row.appendChild(p);
      return;
    }
    const card = document.createElement("div");
    card.className = "loc-card";
    const svg = svgEl("svg", { viewBox: "0 0 248 118", class: "loc-map-svg" });
    svg.appendChild(svgEl("rect", { width: 248, height: 118, fill: "#1e293b" }));
    for (let x = 24; x < 248; x += 28) {
      svg.appendChild(svgEl("line", { x1: x, y1: 0, x2: x, y2: 118, stroke: "#334155", "stroke-width": 1 }));
    }
    for (let y = 20; y < 118; y += 24) {
      svg.appendChild(svgEl("line", { x1: 0, y1: y, x2: 248, y2: y, stroke: "#334155", "stroke-width": 1 }));
    }
    svg.appendChild(svgEl("path", { d: "M0 80 Q90 35 160 72 T248 48", fill: "none", stroke: "#475569", "stroke-width": 6 }));
    svg.appendChild(svgEl("circle", { cx: 124, cy: 56, r: 18, fill: "rgba(0,132,255,0.28)" }));
    svg.appendChild(svgEl("path", { d: "M124 34 C113 34 106 42 106 51 C106 63 124 78 124 78 C124 78 142 63 142 51 C142 42 135 34 124 34 Z", fill: "#fa383e", stroke: "#fff", "stroke-width": 2 }));
    svg.appendChild(svgEl("circle", { cx: 124, cy: 51, r: 5, fill: "#fff" }));
    card.appendChild(svg);

    const body = document.createElement("div");
    body.className = "loc-card-body";
    const lbl = document.createElement("div");
    lbl.className = "loc-card-label";
    lbl.textContent = meta.label || "Shared location";
    const coords = document.createElement("div");
    coords.className = "loc-card-coords";
    coords.textContent = `${lat.toFixed(5)}, ${lng.toFixed(5)}`;
    const links = document.createElement("div");
    links.className = "loc-card-links";
    const osm = document.createElement("a");
    osm.href = `https://www.openstreetmap.org/?mlat=${encodeURIComponent(lat)}&mlon=${encodeURIComponent(lng)}#map=15/${encodeURIComponent(lat)}/${encodeURIComponent(lng)}`;
    osm.target = "_blank";
    osm.rel = "noopener noreferrer";
    osm.textContent = "OpenStreetMap ↗";
    const gm = document.createElement("a");
    gm.href = `https://www.google.com/maps?q=${encodeURIComponent(lat)},${encodeURIComponent(lng)}`;
    gm.target = "_blank";
    gm.rel = "noopener noreferrer";
    gm.textContent = "Google Maps ↗";
    links.append(osm, gm);
    body.append(lbl, coords, links);
    card.appendChild(body);
    row.appendChild(card);
  }

  function openLocationModal() {
    const convId = getActiveConvId();
    if (!convId) { toast("Open a conversation first.", "info"); return; }
    const modal = document.getElementById("location-modal");
    const statusEl = document.getElementById("loc-gps-status");
    const latInp = document.getElementById("loc-lat-input");
    const lngInp = document.getElementById("loc-lng-input");
    const lblInp = document.getElementById("loc-label-input");
    if (!modal || !latInp || !lngInp || !lblInp) return;
    statusEl.textContent = "Tap 'Use Current GPS' or enter coordinates manually.";
    latInp.value = "";
    lngInp.value = "";
    lblInp.value = "";
    modal.hidden = false;

    const gpsBtn = document.getElementById("loc-use-gps-btn");
    if (gpsBtn) {
      gpsBtn.onclick = () => {
        if (!navigator.geolocation) {
          statusEl.textContent = "Geolocation unavailable. Enter coordinates manually.";
          return;
        }
        statusEl.textContent = "Fetching current location...";
        navigator.geolocation.getCurrentPosition(
          (pos) => {
            latInp.value = pos.coords.latitude.toFixed(6);
            lngInp.value = pos.coords.longitude.toFixed(6);
            if (!lblInp.value.trim()) lblInp.value = "My current location";
            statusEl.textContent = `Got GPS fix (±${Math.round(pos.coords.accuracy)}m).`;
          },
          () => {
            statusEl.textContent = "Permission denied or unavailable. Enter coordinates manually.";
          },
          { timeout: 8000 }
        );
      };
    }
  }

  // --- Pre-Send Image Editor (HTML5 Canvas: Crop, Draw, Text, Reset, Apply) ---
  function openImageEditor(file, onApply) {
    const modal = document.getElementById("img-editor-modal");
    const canvas = document.getElementById("img-editor-canvas");
    if (!modal || !canvas) return;
    const ctx2d = canvas.getContext("2d");

    let baseImg = new Image();
    let mode = "draw"; // "draw" | "crop" | "text"
    let brushColor = "#ff3b30";
    let brushSize = 5;
    let isPointerDown = false;
    let cropStart = null;
    let cropRect = null;
    let cropAspect = 0; // 0 = free
    let workCanvas = document.createElement("canvas");
    let workCtx = workCanvas.getContext("2d");

    const objUrl = URL.createObjectURL(file);
    baseImg.onload = () => {
      const maxW = 900;
      const scale = Math.min(1, maxW / Math.max(baseImg.width || 1, baseImg.height || 1));
      const w = Math.max(1, Math.round(baseImg.width * scale));
      const h = Math.max(1, Math.round(baseImg.height * scale));
      workCanvas.width = w;
      workCanvas.height = h;
      workCtx.drawImage(baseImg, 0, 0, w, h);
      canvas.width = w;
      canvas.height = h;
      redraw();
      URL.revokeObjectURL(objUrl);
    };
    baseImg.src = objUrl;

    function redraw() {
      canvas.width = workCanvas.width;
      canvas.height = workCanvas.height;
      ctx2d.drawImage(workCanvas, 0, 0);
      if (mode === "crop" && cropRect) {
        ctx2d.fillStyle = "rgba(0,0,0,0.45)";
        ctx2d.fillRect(0, 0, canvas.width, canvas.height);
        ctx2d.drawImage(
          workCanvas,
          cropRect.x, cropRect.y, cropRect.w, cropRect.h,
          cropRect.x, cropRect.y, cropRect.w, cropRect.h
        );
        ctx2d.strokeStyle = "#0084ff";
        ctx2d.lineWidth = 2;
        ctx2d.strokeRect(cropRect.x, cropRect.y, cropRect.w, cropRect.h);
      }
    }

    function canvasPt(e) {
      const rect = canvas.getBoundingClientRect();
      return {
        x: (e.clientX - rect.left) * (canvas.width / Math.max(1, rect.width)),
        y: (e.clientY - rect.top) * (canvas.height / Math.max(1, rect.height)),
      };
    }

    const setMode = (m) => {
      mode = m;
      cropRect = null;
      modal.querySelectorAll("[data-edtool]").forEach((b) => b.classList.toggle("active", b.dataset.edtool === m));
      const cropBar = document.getElementById("img-ed-crop-bar");
      const textBar = document.getElementById("img-ed-text-bar");
      if (cropBar) cropBar.hidden = m !== "crop";
      if (textBar) textBar.hidden = m !== "text";
      redraw();
    };
    setMode("draw");

    modal.querySelectorAll("[data-edtool]").forEach((b) => {
      b.onclick = () => setMode(b.dataset.edtool);
    });
    modal.querySelectorAll("[data-edcolor]").forEach((b) => {
      b.classList.toggle("active", b.dataset.edcolor === brushColor);
      b.onclick = () => {
        brushColor = b.dataset.edcolor;
        modal.querySelectorAll("[data-edcolor]").forEach((x) => x.classList.toggle("active", x === b));
      };
    });
    const sizeInp = document.getElementById("img-ed-size");
    if (sizeInp) {
      sizeInp.value = String(brushSize);
      sizeInp.oninput = () => { brushSize = Number(sizeInp.value || 5); };
    }
    modal.querySelectorAll("[data-crop-aspect]").forEach((b) => {
      b.onclick = () => {
        cropAspect = Number(b.dataset.cropAspect || 0);
        if (cropAspect > 0) {
          const cw = workCanvas.width;
          const ch = workCanvas.height;
          let rw = cw * 0.85;
          let rh = rw / cropAspect;
          if (rh > ch * 0.85) { rh = ch * 0.85; rw = rh * cropAspect; }
          cropRect = { x: (cw - rw) / 2, y: (ch - rh) / 2, w: rw, h: rh };
          redraw();
        }
      };
    });

    const applyCropBtn = document.getElementById("img-ed-crop-apply");
    if (applyCropBtn) {
      applyCropBtn.onclick = () => {
        if (!cropRect || cropRect.w < 10 || cropRect.h < 10) return;
        const tmp = document.createElement("canvas");
        tmp.width = Math.round(cropRect.w);
        tmp.height = Math.round(cropRect.h);
        tmp.getContext("2d").drawImage(
          workCanvas,
          cropRect.x, cropRect.y, cropRect.w, cropRect.h,
          0, 0, tmp.width, tmp.height
        );
        workCanvas = tmp;
        workCtx = workCanvas.getContext("2d");
        cropRect = null;
        redraw();
      };
    }

    canvas.onpointerdown = (e) => {
      const pt = canvasPt(e);
      if (mode === "text") {
        const txt = (document.getElementById("img-ed-text-input")?.value || "").trim();
        if (!txt) { toast("Type text above, then click on the image.", "info"); return; }
        workCtx.save();
        workCtx.font = `bold ${Math.max(20, Math.round(workCanvas.width / 18))}px system-ui, sans-serif`;
        workCtx.fillStyle = brushColor;
        workCtx.strokeStyle = "rgba(0,0,0,0.65)";
        workCtx.lineWidth = 4;
        workCtx.textAlign = "center";
        workCtx.strokeText(txt, pt.x, pt.y);
        workCtx.fillText(txt, pt.x, pt.y);
        workCtx.restore();
        redraw();
        return;
      }
      isPointerDown = true;
      canvas.setPointerCapture?.(e.pointerId);
      if (mode === "draw") {
        workCtx.beginPath();
        workCtx.moveTo(pt.x, pt.y);
        workCtx.strokeStyle = brushColor;
        workCtx.lineWidth = brushSize;
        workCtx.lineCap = "round";
        workCtx.lineJoin = "round";
      } else if (mode === "crop") {
        cropStart = pt;
        cropRect = { x: pt.x, y: pt.y, w: 0, h: 0 };
      }
    };
    canvas.onpointermove = (e) => {
      if (!isPointerDown) return;
      const pt = canvasPt(e);
      if (mode === "draw") {
        workCtx.lineTo(pt.x, pt.y);
        workCtx.stroke();
        redraw();
      } else if (mode === "crop" && cropStart) {
        let w = pt.x - cropStart.x;
        let h = pt.y - cropStart.y;
        if (cropAspect > 0) h = Math.sign(h || 1) * (Math.abs(w) / cropAspect);
        cropRect = {
          x: Math.max(0, Math.min(cropStart.x, cropStart.x + w)),
          y: Math.max(0, Math.min(cropStart.y, cropStart.y + h)),
          w: Math.min(workCanvas.width, Math.abs(w)),
          h: Math.min(workCanvas.height, Math.abs(h)),
        };
        redraw();
      }
    };
    canvas.onpointerup = () => { isPointerDown = false; };

    document.getElementById("img-ed-reset").onclick = () => {
      const resetImg = new Image();
      const u = URL.createObjectURL(file);
      resetImg.onload = () => {
        const scale = Math.min(1, 900 / Math.max(resetImg.width || 1, resetImg.height || 1));
        workCanvas.width = Math.max(1, Math.round(resetImg.width * scale));
        workCanvas.height = Math.max(1, Math.round(resetImg.height * scale));
        workCtx.drawImage(resetImg, 0, 0, workCanvas.width, workCanvas.height);
        cropRect = null;
        redraw();
        URL.revokeObjectURL(u);
      };
      resetImg.src = u;
    };
    document.getElementById("img-ed-cancel").onclick = () => { modal.hidden = true; };
    document.getElementById("img-ed-apply").onclick = () => {
      workCanvas.toBlob((blob) => {
        if (blob && onApply) {
          const outFile = new File([blob], file.name.replace(/\.(webp)$/i, "") || "edited.png", { type: "image/png" });
          onApply(outFile);
        }
        modal.hidden = true;
      }, "image/png");
    };
    modal.hidden = false;
  }

  // --- Shared Albums Drawer Tab ---
  async function renderAlbumsTab(contentEl, convId, attCtrl) {
    contentEl.replaceChildren();
    const formRow = document.createElement("form");
    formRow.style.cssText = "display:flex;gap:6px;margin-bottom:8px;";
    const nmInp = document.createElement("input");
    nmInp.type = "text";
    nmInp.maxLength = 60;
    nmInp.placeholder = "New album name...";
    nmInp.style.flex = "1";
    const mkBtn = document.createElement("button");
    mkBtn.type = "submit";
    mkBtn.className = "btn-mini";
    mkBtn.textContent = "+ Album";
    formRow.append(nmInp, mkBtn);
    contentEl.appendChild(formRow);

    const listWrap = document.createElement("div");
    listWrap.className = "stack-xs";
    contentEl.appendChild(listWrap);

    async function load() {
      listWrap.replaceChildren();
      const [albResp, medResp] = await Promise.all([
        apiFetch(`/v1/conversations/${convId}/albums`),
        apiFetch(`/api/conversations/${convId}/media?kind=media&limit=30`),
      ]);
      const albums = albResp.ok ? await albResp.json() : [];
      const media = medResp.ok ? await medResp.json() : [];
      if (!albums.length) {
        const empty = document.createElement("div");
        empty.className = "muted";
        empty.style.fontSize = "12px";
        empty.textContent = "No shared albums yet. Create one above!";
        listWrap.appendChild(empty);
        return;
      }
      for (const alb of albums) {
        const card = document.createElement("div");
        card.className = "album-card";
        const head = document.createElement("div");
        head.className = "album-card-head";
        const title = document.createElement("span");
        title.textContent = `📁 ${alb.album_name} (${alb.item_count || 0})`;
        const addBtn = document.createElement("button");
        addBtn.type = "button";
        addBtn.className = "btn btn-ghost";
        addBtn.style.cssText = "font-size:11px;padding:2px 6px;";
        addBtn.textContent = "+ Add";
        addBtn.onclick = async () => {
          const mediaIds = media.map((m) => m.attachment?.file_id).filter(Boolean);
          if (!mediaIds.length) { toast("Share a photo or video first.", "info"); return; }
          const existing = new Set((alb.items || []).map((it) => it.file_id));
          const toAdd = mediaIds.filter((fid) => !existing.has(fid)).slice(0, 6);
          if (!toAdd.length) { toast("All recent media is already in this album.", "info"); return; }
          const r = await apiFetch(`/v1/conversations/${convId}/albums`, {
            method: "POST",
            body: JSON.stringify({ album_name: alb.album_name, attachment_ids: toAdd }),
          });
          if (r.ok) { toast(`Added ${toAdd.length} item(s) to ${alb.album_name}`, "success"); load(); }
        };
        head.append(title, addBtn);
        card.appendChild(head);

        if ((alb.items || []).length) {
          const grid = document.createElement("div");
          grid.className = "media-grid";
          for (const it of alb.items) {
            const cell = document.createElement("div");
            cell.className = "album-item-cell";
            const img = document.createElement("img");
            img.alt = it.name || "Album item";
            if (it.thumb) img.src = it.thumb;
            else if (attCtrl) attCtrl.getSignedFileUrl(it.file_id).then((u) => { if (u) img.src = u; });
            img.onclick = () => attCtrl?.openLightbox(convId, it.file_id);
            const rm = document.createElement("button");
            rm.type = "button";
            rm.className = "album-item-rm";
            rm.textContent = "✕";
            rm.title = "Remove from album";
            rm.onclick = async (e) => {
              e.stopPropagation();
              const r = await apiFetch(
                `/v1/conversations/${convId}/albums/${encodeURIComponent(alb.album_name)}/items/${encodeURIComponent(it.file_id)}`,
                { method: "DELETE" }
              );
              if (r.ok) load();
            };
            cell.append(img, rm);
            grid.appendChild(cell);
          }
          card.appendChild(grid);
        }
        listWrap.appendChild(card);
      }
    }

    formRow.onsubmit = async (e) => {
      e.preventDefault();
      const name = nmInp.value.trim();
      if (!name) return;
      const r = await apiFetch(`/v1/conversations/${convId}/albums`, {
        method: "POST",
        body: JSON.stringify({ album_name: name, attachment_ids: [] }),
      });
      if (r.ok) {
        nmInp.value = "";
        toast(`Album "${name}" created`, "success");
        load();
      } else {
        const err = await r.json().catch(() => ({}));
        toast(err.detail || "Could not create album", "error");
      }
    };
    load();
  }

  function initModals() {
    const pollForm = document.getElementById("poll-create-form");
    const pollClose = document.getElementById("poll-create-close");
    if (pollClose) pollClose.onclick = () => { document.getElementById("poll-create-modal").hidden = true; };
    if (pollForm) {
      pollForm.onsubmit = async (e) => {
        e.preventDefault();
        const convId = getActiveConvId();
        const question = (document.getElementById("poll-question-input")?.value || "").trim();
        const options = Array.from(document.querySelectorAll(".poll-option-input"))
          .map((el) => el.value.trim())
          .filter(Boolean);
        const allow_multiple = Boolean(document.getElementById("poll-allow-multiple")?.checked);
        if (!convId || !question || options.length < 2) {
          toast("Enter a question and at least 2 options.", "warning");
          return;
        }
        const r = await apiFetch(`/v1/conversations/${convId}/polls`, {
          method: "POST",
          body: JSON.stringify({ question, options, allow_multiple }),
        });
        if (r.ok) {
          document.getElementById("poll-create-modal").hidden = true;
          toast("Poll created", "success");
        } else {
          const err = await r.json().catch(() => ({}));
          toast(err.detail || "Could not create poll", "error");
        }
      };
    }

    const locForm = document.getElementById("location-form");
    const locClose = document.getElementById("location-close");
    if (locClose) locClose.onclick = () => { document.getElementById("location-modal").hidden = true; };
    if (locForm) {
      locForm.onsubmit = (e) => {
        e.preventDefault();
        const lat = Number(document.getElementById("loc-lat-input")?.value);
        const lng = Number(document.getElementById("loc-lng-input")?.value);
        const label = (document.getElementById("loc-label-input")?.value || "Shared location").trim();
        if (!Number.isFinite(lat) || !Number.isFinite(lng) || lat < -90 || lat > 90 || lng < -180 || lng > 180) {
          toast("Enter valid latitude (-90..90) and longitude (-180..180).", "warning");
          return;
        }
        sendRichMessage("location", `📍 ${label}`, { lat, lng, label });
        document.getElementById("location-modal").hidden = true;
      };
    }
  }

  return {
    initModals,
    renderStickerBubble,
    renderStickerPicker,
    renderGifBubble,
    renderGifPicker,
    maybeAttachLinkPreview,
    renderPhotoGridBubble,
    renderPollCard,
    openCreatePollModal,
    renderLocationCard,
    openLocationModal,
    openImageEditor,
    renderAlbumsTab,
  };
}
