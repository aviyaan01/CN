/**
 * Step 7: Ephemeral & Social Features Controller
 * - 24-Hour Stories (Text w/ gradients or Photo/Video upload, viewer list, private DM reply, full-screen auto-advancing viewer)
 * - 60-Character Notes (24h TTL, live 0/60 counter, quick DM reply popover)
 * - Vanish Mode & Disappearing Messages (toggle modal, dark/purple theme, screenshot detection alert, vanish:clear on close)
 *
 * Security: Zero unsafe innerHTML with raw user strings. Strict timer cleanup on close.
 */

import { showToast } from "/static/js/ui.js";

const STORY_GRADIENTS = [
  { id: "gradient_blue", label: "Blue" },
  { id: "gradient_messenger", label: "Messenger" },
  { id: "gradient_sunset", label: "Sunset" },
  { id: "gradient_emerald", label: "Emerald" },
  { id: "gradient_berry", label: "Berry" },
  { id: "gradient_dark", label: "Midnight" },
];

function fmtDispLabel(sec) {
  if (!sec) return "Off";
  if (sec === 300) return "5m";
  if (sec === 3600) return "1h";
  if (sec === 86400) return "24h";
  if (sec === 604800) return "7d";
  return `${sec}s`;
}

export function createEphemeralSocialController(deps) {
  const {
    apiFetch,
    toast,
    getWs,
    getCurrentUser,
    getActiveConvId,
    getConversations,
    applyAvatarEl,
    refreshConversations,
    onSocialUpdated,
  } = deps;

  let storyGroups = [];
  let notes = [];
  let selectedGradient = "gradient_messenger";

  // Story viewer state & timers (ALWAYS cleared on close!)
  let viewerGroupIdx = 0;
  let viewerStoryIdx = 0;
  let viewerTimerId = null;
  let viewerProgress = 0;
  let viewerPaused = false;
  let viewerActiveVideo = null;

  function clearViewerTimers() {
    if (viewerTimerId) {
      clearInterval(viewerTimerId);
      viewerTimerId = null;
    }
    if (viewerActiveVideo) {
      try { viewerActiveVideo.pause(); } catch {}
      viewerActiveVideo = null;
    }
  }

  async function refreshSocial() {
    try {
      const [sResp, nResp] = await Promise.all([
        apiFetch("/v1/stories"),
        apiFetch("/v1/notes"),
      ]);
      if (sResp.ok) storyGroups = await sResp.json();
      if (nResp.ok) notes = await nResp.json();
    } catch {}
    if (onSocialUpdated) onSocialUpdated();
  }

  function renderTray(trayEl, onlineDmPeers, onOpenDm) {
    if (!trayEl) return;
    trayEl.replaceChildren();
    const me = getCurrentUser();
    const myNote = notes.find((n) => n.is_self);
    const myStoryGroup = storyGroups.find((g) => g.is_self);

    // 1. Your Note + Your Story card
    if (me) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tray-item";
      const pill = document.createElement("span");
      pill.className = `tray-note-pill ${myNote ? "has-note" : ""}`;
      pill.textContent = myNote ? myNote.content : "+ Note";
      pill.title = myNote ? myNote.content : "Share a 24h note";
      const ring = document.createElement("div");
      ring.className = `tray-avatar-ring ${myStoryGroup ? "story-unseen" : ""}`;
      const av = document.createElement("span");
      av.className = "avatar-circle";
      applyAvatarEl(av, me);
      ring.appendChild(av);
      const nm = document.createElement("span");
      nm.className = "tray-name";
      nm.textContent = "Your note";
      btn.append(pill, ring, nm);
      btn.onclick = () => openNoteModal();
      trayEl.appendChild(btn);
    }

    // 2. Friends' Active Notes (clickable for quick DM reply)
    const shownUids = new Set(me ? [me.id] : []);
    for (const n of notes) {
      if (n.is_self) continue;
      shownUids.add(n.user_id);
      const sg = storyGroups.find((g) => g.author_id === n.user_id);
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tray-item";
      const pill = document.createElement("span");
      pill.className = "tray-note-pill has-note";
      pill.textContent = n.content;
      pill.title = n.content;
      const ring = document.createElement("div");
      ring.className = `tray-avatar-ring ${sg ? (sg.has_unviewed ? "story-unseen" : "story-seen") : ""}`;
      const av = document.createElement("span");
      av.className = "avatar-circle";
      applyAvatarEl(av, n);
      ring.appendChild(av);
      const nm = document.createElement("span");
      nm.className = "tray-name";
      nm.textContent = n.display_name || n.username;
      btn.append(pill, ring, nm);
      btn.onclick = () => openNoteReplyModal(n);
      trayEl.appendChild(btn);
    }

    // 3. Friends with Active Stories (not already shown via note)
    storyGroups.forEach((g, gIdx) => {
      if (g.is_self || shownUids.has(g.author_id)) return;
      shownUids.add(g.author_id);
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tray-item";
      const ring = document.createElement("div");
      ring.className = `tray-avatar-ring ${g.has_unviewed ? "story-unseen" : "story-seen"}`;
      const av = document.createElement("span");
      av.className = "avatar-circle";
      applyAvatarEl(av, g);
      ring.appendChild(av);
      const nm = document.createElement("span");
      nm.className = "tray-name";
      nm.textContent = g.display_name || g.username;
      btn.append(ring, nm);
      btn.onclick = () => openStoryViewer(gIdx, 0);
      trayEl.appendChild(btn);
    });

    // 4. Online DM peers without note/story
    for (const c of onlineDmPeers || []) {
      if (!c.other_user || shownUids.has(c.other_user.id)) continue;
      shownUids.add(c.other_user.id);
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tray-item";
      const ring = document.createElement("div");
      ring.className = "tray-avatar-ring avatar-wrap";
      const av = document.createElement("span");
      av.className = "avatar-circle";
      applyAvatarEl(av, c.other_user);
      const dot = document.createElement("span");
      dot.className = "avatar-online-dot";
      ring.append(av, dot);
      const nm = document.createElement("span");
      nm.className = "tray-name";
      nm.textContent = c.other_user.display_label || c.other_user.display_name || c.other_user.username;
      btn.append(ring, nm);
      btn.onclick = () => onOpenDm(c.id);
      trayEl.appendChild(btn);
    }
  }

  function renderStoriesTab(wrap) {
    if (!wrap) return;
    wrap.replaceChildren();
    const grid = document.createElement("div");
    grid.className = "stories-grid";

    // "Add Story" creator card
    const addCard = document.createElement("button");
    addCard.type = "button";
    addCard.className = "story-add-card";
    const plus = document.createElement("div");
    plus.style.cssText = "font-size:28px;font-weight:700;";
    plus.textContent = "+";
    const lbl = document.createElement("div");
    lbl.style.cssText = "font-size:13px;font-weight:700;";
    lbl.textContent = "Add Story";
    const sub = document.createElement("div");
    sub.className = "muted";
    sub.style.fontSize = "11px";
    sub.textContent = "24h Text, Photo or Video";
    addCard.append(plus, lbl, sub);
    addCard.onclick = () => openStoryCreatorModal();
    grid.appendChild(addCard);

    storyGroups.forEach((g, gIdx) => {
      const latest = g.stories[g.stories.length - 1];
      if (!latest) return;
      const card = document.createElement("button");
      card.type = "button";
      card.className = `story-preview-card story-bg-${latest.bg_style || "gradient_blue"} ${g.has_unviewed ? "unseen" : ""}`;
      if (latest.media_type === "image" && latest.media_url) {
        card.style.backgroundImage = `linear-gradient(to top, rgba(0,0,0,0.65), rgba(0,0,0,0.15)), url("${encodeURI(latest.media_url)}")`;
      }
      const av = document.createElement("span");
      av.className = "avatar-circle sm";
      applyAvatarEl(av, g);
      const cap = document.createElement("div");
      cap.className = "story-card-caption";
      cap.textContent = latest.caption || (latest.media_type === "video" ? "🎬 Video Story" : "📷 Photo Story");
      const auth = document.createElement("div");
      auth.className = "story-card-author";
      auth.textContent = g.is_self ? `Your Story (${g.stories.length})` : g.display_name;
      card.append(av, cap, auth);
      card.onclick = () => openStoryViewer(gIdx, 0);
      grid.appendChild(card);
    });
    wrap.appendChild(grid);
  }

  // --- Note Composer (60-char live counter) ---
  function openNoteModal() {
    const modal = document.getElementById("note-modal");
    const inp = document.getElementById("note-content-input");
    const cnt = document.getElementById("note-char-count");
    const delBtn = document.getElementById("note-delete-btn");
    if (!modal || !inp || !cnt) return;
    const mine = notes.find((n) => n.is_self);
    inp.value = mine ? mine.content : "";
    cnt.textContent = `${inp.value.length}/60`;
    if (delBtn) delBtn.hidden = !mine;
    inp.oninput = () => {
      cnt.textContent = `${inp.value.length}/60`;
    };
    modal.hidden = false;
    inp.focus();
  }

  function openNoteReplyModal(note) {
    const modal = document.getElementById("note-reply-modal");
    const authorEl = document.getElementById("note-reply-author");
    const quoteEl = document.getElementById("note-reply-quote");
    const inp = document.getElementById("note-reply-input");
    if (!modal || !authorEl || !quoteEl || !inp) return;
    authorEl.textContent = `${note.display_name || note.username}'s note`;
    quoteEl.textContent = `"${note.content}"`;
    inp.value = "";
    modal.dataset.targetUid = String(note.user_id);
    modal.dataset.noteContent = note.content;
    modal.hidden = false;
    inp.focus();
  }

  // --- Story Creator Modal ---
  function openStoryCreatorModal() {
    const modal = document.getElementById("story-create-modal");
    const capInp = document.getElementById("story-caption-input");
    const urlInp = document.getElementById("story-media-url-input");
    const typeSel = document.getElementById("story-type-select");
    const musicInp = document.getElementById("story-music-input");
    const swWrap = document.getElementById("story-gradient-swatches");
    if (!modal || !swWrap) return;
    if (capInp) capInp.value = "";
    if (urlInp) urlInp.value = "";
    if (musicInp) musicInp.value = "";
    if (typeSel) typeSel.value = "text";
    swWrap.replaceChildren();
    for (const g of STORY_GRADIENTS) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = `story-swatch story-bg-${g.id} ${g.id === selectedGradient ? "active" : ""}`;
      b.title = g.label;
      b.onclick = () => {
        selectedGradient = g.id;
        swWrap.querySelectorAll("button").forEach((x) => x.classList.toggle("active", x === b));
      };
      swWrap.appendChild(b);
    }
    const urlRow = document.getElementById("story-media-url-row");
    if (urlRow) urlRow.hidden = true;
    if (typeSel) {
      typeSel.onchange = () => {
        if (urlRow) urlRow.hidden = typeSel.value === "text";
      };
    }
    modal.hidden = false;
  }

  // --- Full-Screen Story Viewer ---
  function closeStoryViewer() {
    clearViewerTimers();
    const modal = document.getElementById("story-viewer-modal");
    if (modal) modal.hidden = true;
    const vwDrawer = document.getElementById("story-viewers-drawer");
    if (vwDrawer) vwDrawer.hidden = true;
  }

  function advanceViewer(delta) {
    const grp = storyGroups[viewerGroupIdx];
    if (!grp) { closeStoryViewer(); return; }
    const nextIdx = viewerStoryIdx + delta;
    if (nextIdx >= 0 && nextIdx < grp.stories.length) {
      openStoryViewer(viewerGroupIdx, nextIdx);
    } else if (delta > 0 && viewerGroupIdx + 1 < storyGroups.length) {
      openStoryViewer(viewerGroupIdx + 1, 0);
    } else if (delta < 0 && viewerGroupIdx - 1 >= 0) {
      const prevGrp = storyGroups[viewerGroupIdx - 1];
      openStoryViewer(viewerGroupIdx - 1, Math.max(0, prevGrp.stories.length - 1));
    } else {
      closeStoryViewer();
    }
  }

  function openStoryViewer(gIdx, sIdx = 0) {
    clearViewerTimers();
    const grp = storyGroups[gIdx];
    if (!grp || !grp.stories[sIdx]) { closeStoryViewer(); return; }
    viewerGroupIdx = gIdx;
    viewerStoryIdx = sIdx;
    viewerProgress = 0;
    viewerPaused = false;
    const st = grp.stories[sIdx];

    const modal = document.getElementById("story-viewer-modal");
    const frame = document.getElementById("story-viewer-frame");
    const barsEl = document.getElementById("story-progress-bars");
    const stageEl = document.getElementById("story-viewer-stage");
    const avEl = document.getElementById("sv-author-avatar");
    const nmEl = document.getElementById("sv-author-name");
    const footEl = document.getElementById("story-viewer-foot");
    const vwDrawer = document.getElementById("story-viewers-drawer");
    if (!modal || !frame || !barsEl || !stageEl) return;
    if (vwDrawer) vwDrawer.hidden = true;

    frame.className = `story-viewer-frame story-bg-${st.bg_style || "gradient_blue"}`;
    if (avEl) applyAvatarEl(avEl, grp);
    if (nmEl) nmEl.textContent = grp.is_self ? "Your Story" : (grp.display_name || grp.username);

    // Segmented progress bars
    barsEl.replaceChildren();
    const fillEls = grp.stories.map((_, i) => {
      const seg = document.createElement("div");
      seg.className = "story-prog-seg";
      const fill = document.createElement("div");
      fill.className = "story-prog-fill";
      fill.style.width = i < sIdx ? "100%" : "0%";
      seg.appendChild(fill);
      barsEl.appendChild(seg);
      return fill;
    });

    stageEl.replaceChildren();
    if (st.music_label) {
      const mb = document.createElement("div");
      mb.className = "story-music-badge";
      mb.textContent = `🎵 ${st.music_label}`;
      stageEl.appendChild(mb);
    }
    if (st.media_type === "image" && st.media_url) {
      const img = document.createElement("img");
      img.src = st.media_url;
      img.alt = st.caption || "Story";
      stageEl.appendChild(img);
      if (st.caption) {
        const cap = document.createElement("div");
        cap.style.cssText = "position:absolute;bottom:84px;left:16px;right:16px;font-weight:700;text-shadow:0 2px 6px rgba(0,0,0,0.65);";
        cap.textContent = st.caption;
        stageEl.appendChild(cap);
      }
    } else if (st.media_type === "video" && st.media_url) {
      const vid = document.createElement("video");
      vid.src = st.media_url;
      vid.autoplay = true;
      vid.playsInline = true;
      vid.onended = () => advanceViewer(1);
      viewerActiveVideo = vid;
      stageEl.appendChild(vid);
    } else {
      const hero = document.createElement("div");
      hero.className = "story-text-hero";
      hero.textContent = st.caption || "";
      stageEl.appendChild(hero);
    }

    // Bottom bar: author gets "Seen by N" + Delete; viewer gets private reply input
    footEl.replaceChildren();
    if (grp.is_self) {
      const seenBtn = document.createElement("button");
      seenBtn.type = "button";
      seenBtn.className = "btn";
      seenBtn.style.flex = "1";
      seenBtn.textContent = `👁 Seen by ${st.view_count || 0}`;
      seenBtn.onclick = async () => {
        viewerPaused = true;
        const r = await apiFetch(`/v1/stories/${st.id}/viewers`);
        if (!r.ok || !vwDrawer) return;
        const list = await r.json();
        vwDrawer.replaceChildren();
        const hdr = document.createElement("div");
        hdr.style.cssText = "display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;";
        const ht = document.createElement("strong");
        ht.textContent = `Viewers (${list.length})`;
        const cl = document.createElement("button");
        cl.type = "button"; cl.className = "btn btn-ghost"; cl.textContent = "✕";
        cl.onclick = () => { vwDrawer.hidden = true; viewerPaused = false; };
        hdr.append(ht, cl);
        vwDrawer.appendChild(hdr);
        if (!list.length) {
          const e = document.createElement("div");
          e.className = "muted"; e.style.fontSize = "12px"; e.textContent = "No views yet.";
          vwDrawer.appendChild(e);
        } else {
          for (const vw of list) {
            const row = document.createElement("div");
            row.style.cssText = "display:flex;justify-content:space-between;font-size:12px;padding:4px 0;";
            const n = document.createElement("span"); n.textContent = vw.display_name || vw.username;
            const t = document.createElement("span"); t.className = "muted";
            t.textContent = new Date(vw.viewed_at * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
            row.append(n, t);
            vwDrawer.appendChild(row);
          }
        }
        vwDrawer.hidden = false;
      };
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-danger";
      delBtn.textContent = "Delete";
      delBtn.onclick = async () => {
        const r = await apiFetch(`/v1/stories/${st.id}`, { method: "DELETE" });
        if (r.ok) {
          toast("Story deleted", "info");
          closeStoryViewer();
          await refreshSocial();
        }
      };
      footEl.append(seenBtn, delBtn);
    } else {
      const rInp = document.createElement("input");
      rInp.type = "text";
      rInp.className = "story-reply-input";
      rInp.placeholder = `Reply to ${grp.display_name || "story"}...`;
      rInp.onfocus = () => { viewerPaused = true; };
      rInp.onblur = () => { viewerPaused = false; };
      const sendB = document.createElement("button");
      sendB.type = "button";
      sendB.className = "btn btn-primary";
      sendB.textContent = "Send";
      const doReply = async (txt) => {
        const clean = String(txt || "").trim();
        if (!clean) return;
        const r = await apiFetch(`/v1/stories/${st.id}/reply`, {
          method: "POST",
          body: JSON.stringify({ text: clean }),
        });
        if (r.ok) {
          rInp.value = "";
          toast("Reply sent to DM!", "success");
          refreshConversations();
        } else {
          toast("Could not send reply", "error");
        }
      };
      sendB.onclick = () => doReply(rInp.value);
      rInp.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); doReply(rInp.value); } };
      const reactB = document.createElement("button");
      reactB.type = "button"; reactB.className = "btn btn-ghost"; reactB.textContent = "❤️";
      reactB.onclick = () => doReply("❤️");
      footEl.append(rInp, reactB, sendB);

      // Record view idempotently
      apiFetch(`/v1/stories/${st.id}/view`, { method: "POST" }).then(() => {
        st.viewed_by_me = true;
        grp.has_unviewed = grp.stories.some((x) => !x.viewed_by_me);
        if (onSocialUpdated) onSocialUpdated();
      }).catch(() => {});
    }

    modal.hidden = false;
    if (st.media_type !== "video") {
      viewerTimerId = setInterval(() => {
        if (viewerPaused) return;
        viewerProgress += 1.6; // ~5 seconds
        fillEls[sIdx].style.width = `${Math.min(100, viewerProgress)}%`;
        if (viewerProgress >= 100) advanceViewer(1);
      }, 80);
    }
  }

  // --- Vanish Mode & Disappearing Messages UI ---
  function openEphemeralModal(conv) {
    if (!conv) return;
    const modal = document.getElementById("ephemeral-modal");
    const vChk = document.getElementById("eph-vanish-toggle");
    const dSel = document.getElementById("eph-disp-select");
    if (!modal || !vChk || !dSel) return;
    vChk.checked = Boolean(conv.vanish_mode);
    dSel.value = conv.disappearing_sec ? String(conv.disappearing_sec) : "0";
    modal.dataset.convId = String(conv.id);
    modal.hidden = false;
  }

  function applyVanishUi(conv) {
    const convView = document.getElementById("conv-view");
    const banner = document.getElementById("vanish-mode-banner");
    const txtEl = document.getElementById("vanish-banner-text");
    const isVanish = Boolean(conv && conv.vanish_mode);
    const hasDisp = Boolean(conv && conv.disappearing_sec);
    if (convView) convView.classList.toggle("vanish-active", isVanish);
    if (banner) banner.hidden = !(isVanish || hasDisp);
    if (txtEl && conv) {
      if (isVanish) txtEl.textContent = "👻 Vanish Mode is on — seen messages disappear when you close the chat.";
      else if (hasDisp) txtEl.textContent = `⏳ Disappearing messages: ${fmtDispLabel(conv.disappearing_sec)}.`;
    }
  }

  function renderSocialReplyChip(row, msg) {
    const meta = msg.metadata;
    if (!meta) return;
    if (meta.story_reply) {
      const chip = document.createElement("div");
      chip.className = "social-reply-chip";
      chip.textContent = `Replied to story: ${meta.story_reply.preview_text || meta.story_reply.media_type}`;
      row.appendChild(chip);
    } else if (meta.note_reply) {
      const chip = document.createElement("div");
      chip.className = "social-reply-chip";
      chip.textContent = `Replied to note: "${meta.note_reply.content || ""}"`;
      row.appendChild(chip);
    }
  }

  function initModals() {
    document.getElementById("note-modal-close")?.addEventListener("click", () => { document.getElementById("note-modal").hidden = true; });
    document.getElementById("note-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const val = (document.getElementById("note-content-input")?.value || "").trim();
      if (!val || val.length > 60) { toast("Note must be 1–60 characters.", "warning"); return; }
      const r = await apiFetch("/v1/notes", { method: "POST", body: JSON.stringify({ content: val }) });
      if (r.ok) {
        document.getElementById("note-modal").hidden = true;
        toast("Note shared for 24h!", "success");
        await refreshSocial();
      } else {
        const err = await r.json().catch(() => ({}));
        toast(err.detail || "Could not share note", "error");
      }
    });
    document.getElementById("note-delete-btn")?.addEventListener("click", () => {
      const prevIdx = notes.findIndex((n) => n.is_self);
      const prevNote = prevIdx >= 0 ? { ...notes[prevIdx] } : null;
      document.getElementById("note-modal").hidden = true;
      if (prevNote) {
        notes = notes.filter((n) => !n.is_self);
        onSocialUpdated?.();
      }
      showToast("Note cleared", {
        type: "info",
        duration: 5000,
        actionLabel: "Undo",
        onAction: () => {
          if (prevNote) {
            notes.unshift(prevNote);
            onSocialUpdated?.();
            showToast("Note restored", { type: "success" });
          }
        },
        onExpire: async () => {
          await apiFetch("/v1/notes", { method: "DELETE" });
          await refreshSocial();
        },
      });
    });

    document.getElementById("note-reply-close")?.addEventListener("click", () => { document.getElementById("note-reply-modal").hidden = true; });
    document.getElementById("note-reply-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const modal = document.getElementById("note-reply-modal");
      const targetUid = Number(modal.dataset.targetUid || 0);
      const noteContent = modal.dataset.noteContent || "";
      const txt = (document.getElementById("note-reply-input")?.value || "").trim();
      if (!targetUid || !txt) return;
      const r = await apiFetch("/v1/conversations", {
        method: "POST",
        body: JSON.stringify({ type: "direct", user_id: targetUid }),
      });
      if (r.ok) {
        const dm = await r.json();
        const ws = getWs();
        if (ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({
            type: "message:send",
            conversation_id: dm.id,
            client_msg_id: `nrep-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
            content: txt,
            text: txt,
            metadata: { note_reply: { content: noteContent } },
          }));
        }
        modal.hidden = true;
        toast("Note reply sent!", "success");
        refreshConversations();
      }
    });

    document.getElementById("story-create-close")?.addEventListener("click", () => { document.getElementById("story-create-modal").hidden = true; });
    document.getElementById("story-create-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const media_type = document.getElementById("story-type-select")?.value || "text";
      const caption = (document.getElementById("story-caption-input")?.value || "").trim();
      const media_url = (document.getElementById("story-media-url-input")?.value || "").trim() || null;
      const music_label = (document.getElementById("story-music-input")?.value || "").trim();
      const r = await apiFetch("/v1/stories", {
        method: "POST",
        body: JSON.stringify({ media_type, media_url, caption, bg_style: selectedGradient, music_label }),
      });
      if (r.ok) {
        document.getElementById("story-create-modal").hidden = true;
        toast("Story posted for 24h!", "success");
        await refreshSocial();
      } else {
        const err = await r.json().catch(() => ({}));
        toast(err.detail || "Could not post story", "error");
      }
    });

    document.getElementById("sv-close-btn")?.addEventListener("click", closeStoryViewer);
    document.getElementById("story-tap-prev")?.addEventListener("click", () => advanceViewer(-1));
    document.getElementById("story-tap-next")?.addEventListener("click", () => advanceViewer(1));
    const stage = document.getElementById("story-viewer-stage");
    if (stage) {
      stage.addEventListener("pointerdown", () => { viewerPaused = true; });
      stage.addEventListener("pointerup", () => { viewerPaused = false; });
    }

    document.getElementById("ephemeral-close")?.addEventListener("click", () => { document.getElementById("ephemeral-modal").hidden = true; });
    document.getElementById("ephemeral-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const modal = document.getElementById("ephemeral-modal");
      const convId = Number(modal.dataset.convId || getActiveConvId() || 0);
      if (!convId) return;
      const vanish_mode = Boolean(document.getElementById("eph-vanish-toggle")?.checked);
      const dispVal = Number(document.getElementById("eph-disp-select")?.value || 0);
      const body = dispVal > 0
        ? { vanish_mode, disappearing_sec: dispVal }
        : { vanish_mode, clear_disappearing: true };
      const r = await apiFetch(`/v1/conversations/${convId}/ephemeral`, {
        method: "PATCH",
        body: JSON.stringify(body),
      });
      if (r.ok) {
        modal.hidden = true;
        await refreshConversations();
        const conv = getConversations().find((x) => x.id === convId);
        applyVanishUi(conv);
        toast("Ephemeral settings updated", "success");
      } else {
        const err = await r.json().catch(() => ({}));
        toast(err.detail || "Could not update ephemeral settings", "error");
      }
    });

    document.getElementById("vanish-screenshot-test-btn")?.addEventListener("click", () => {
      const cid = getActiveConvId();
      if (!cid) return;
      const ws = getWs();
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "ephemeral:screenshot", conversation_id: cid }));
      } else {
        apiFetch(`/v1/conversations/${cid}/screenshot-alert`, { method: "POST" });
      }
    });

    // Screenshot keyboard shortcut listener (PrintScreen, Meta+Shift+3/4/5)
    document.addEventListener("keydown", (e) => {
      const cid = getActiveConvId();
      if (!cid) return;
      const conv = getConversations().find((x) => x.id === cid);
      if (!conv || !(conv.vanish_mode || conv.disappearing_sec)) return;
      const isShot =
        e.key === "PrintScreen" ||
        (e.metaKey && e.shiftKey && ["3", "4", "5"].includes(e.key));
      if (isShot) {
        const ws = getWs();
        if (ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: "ephemeral:screenshot", conversation_id: cid }));
        }
      }
    });
  }

  return {
    initModals,
    refreshSocial,
    renderTray,
    renderStoriesTab,
    openEphemeralModal,
    applyVanishUi,
    renderSocialReplyChip,
    closeStoryViewer,
    fmtDispLabel,
  };
}
