/**
 * Modular controller for Step 4:
 * - Group Chats & Member Management (title, avatar, roles, nicknames)
 * - @mention autocomplete + bubble highlight
 * - Chat Organization (pin, mute durations, archive, mark unread, delete thread, message requests)
 * - Relationships & Safety Controls (friends, pending requests, block, restrict, report)
 */

export function createGroupsOrgController(deps) {
  const {
    apiFetch,
    toast,
    applyAvatarEl,
    convDisplayName,
    getConversations,
    getContacts,
    getCurrentUser,
    getActiveConvId,
    refreshConversations,
    refreshContacts,
    openConversation,
    showDetailPane,
    renderChatList,
    updateConvHeader,
    resizeAvatarFile,
    openCreateGroupWizard,
  } = deps;

  let relationships = { friends: [], pending_sent: [], pending_received: [], blocked: [], restricted: [] };
  let messageRequests = [];
  const memberCache = new Map(); // convId -> [{ user_id, username, display_name, display_label, nickname, role, avatar_color, avatar_data }]
  let mentionMatches = [];
  let mentionActiveIdx = 0;
  let mentionTokenRange = null; // { start, end }
  let pendingMentions = new Map(); // lowercase username -> { user_id, username }

  function updatePeopleBadge() {
    const badge = document.getElementById("people-req-badge");
    if (!badge) return;
    const count = (relationships.pending_received?.length || 0) + (messageRequests?.length || 0);
    badge.textContent = count > 99 ? "99+" : String(count);
    badge.hidden = count === 0;
  }

  async function refreshRelationships() {
    try {
      const r = await apiFetch("/v1/relationships");
      if (r.ok) relationships = await r.json();
    } catch {}
    updatePeopleBadge();
    return relationships;
  }

  async function refreshMessageRequests() {
    try {
      const r = await apiFetch("/v1/conversations?folder=requests&limit=50");
      if (r.ok) {
        const d = await r.json();
        messageRequests = d.items || [];
      }
    } catch {}
    updatePeopleBadge();
    return messageRequests;
  }

  function getRelationshipStatusForUser(targetUserId, fallbackStatus = "none") {
    const tid = Number(targetUserId);
    if (!tid) return "none";
    if ((relationships.blocked || []).some((u) => Number(u.user_id ?? u.id) === tid)) return "blocked";
    if ((relationships.friends || []).some((u) => Number(u.user_id ?? u.id) === tid)) return "friend";
    if ((relationships.pending_received || []).some((u) => Number(u.user_id ?? u.id) === tid)) return "pending_received";
    if ((relationships.pending_sent || []).some((u) => Number(u.user_id ?? u.id) === tid)) return "pending_sent";
    return fallbackStatus || "none";
  }

  function createFriendActionControls(targetUserId, options = {}) {
    const { compact = false, initialStatus = "none", onUpdated = null } = options;
    const tid = Number(targetUserId);
    const wrap = document.createElement("div");
    wrap.style.cssText = compact
      ? "display:flex;gap:6px;align-items:center;flex-wrap:wrap;"
      : "display:flex;gap:8px;align-items:center;justify-content:center;flex-wrap:wrap;";

    function render(statusOverride = null) {
      wrap.replaceChildren();
      const st = statusOverride || getRelationshipStatusForUser(tid, initialStatus);
      const btnCls = compact ? "btn-mini" : "btn";
      if (st === "blocked") {
        const tag = document.createElement("span");
        tag.className = "muted";
        tag.style.fontSize = "12px";
        tag.textContent = "Blocked";
        wrap.appendChild(tag);
        return;
      }
      if (st === "friend") {
        if (!compact) {
          const badge = document.createElement("span");
          badge.className = "badge";
          badge.style.cssText = "background:rgba(49,162,76,0.16);color:#31A24C;padding:6px 10px;border-radius:999px;font-weight:600;font-size:12px;";
          badge.textContent = "✓ Friends";
          wrap.appendChild(badge);
        }
        const rmBtn = document.createElement("button");
        rmBtn.type = "button";
        rmBtn.className = compact ? "btn btn-ghost" : "btn";
        rmBtn.style.fontSize = compact ? "12px" : "";
        rmBtn.textContent = "Remove Friend";
        rmBtn.onclick = async (e) => {
          e.stopPropagation();
          rmBtn.disabled = true;
          const ok = await removeRelationship(tid, "friend");
          if (ok) {
            toast("Friend removed", "info");
            render("none");
            if (onUpdated) await onUpdated("none");
          } else {
            rmBtn.disabled = false;
          }
        };
        wrap.appendChild(rmBtn);
        return;
      }
      if (st === "pending_received") {
        const accBtn = document.createElement("button");
        accBtn.type = "button";
        accBtn.className = compact ? "btn-mini" : "btn btn-primary";
        accBtn.textContent = "Accept Friend";
        accBtn.onclick = async (e) => {
          e.stopPropagation();
          accBtn.disabled = true;
          const res = await setRelationship(tid, "accept");
          if (res) {
            toast("Friend request accepted", "success");
            render("friend");
            if (onUpdated) await onUpdated("friend");
          } else {
            accBtn.disabled = false;
          }
        };
        const decBtn = document.createElement("button");
        decBtn.type = "button";
        decBtn.className = "btn btn-ghost";
        decBtn.style.fontSize = compact ? "12px" : "";
        decBtn.textContent = "Decline";
        decBtn.onclick = async (e) => {
          e.stopPropagation();
          decBtn.disabled = true;
          const res = await setRelationship(tid, "decline");
          if (res) {
            toast("Friend request declined", "info");
            render("none");
            if (onUpdated) await onUpdated("none");
          } else {
            decBtn.disabled = false;
          }
        };
        wrap.append(accBtn, decBtn);
        return;
      }
      if (st === "pending_sent") {
        const sentBtn = document.createElement("button");
        sentBtn.type = "button";
        sentBtn.className = btnCls;
        sentBtn.disabled = true;
        sentBtn.textContent = "Request Sent";
        const canBtn = document.createElement("button");
        canBtn.type = "button";
        canBtn.className = "btn btn-ghost";
        canBtn.style.fontSize = compact ? "12px" : "";
        canBtn.textContent = "Cancel";
        canBtn.onclick = async (e) => {
          e.stopPropagation();
          canBtn.disabled = true;
          const res = await setRelationship(tid, "cancel");
          if (res) {
            toast("Friend request cancelled", "info");
            render("none");
            if (onUpdated) await onUpdated("none");
          } else {
            canBtn.disabled = false;
          }
        };
        wrap.append(sentBtn, canBtn);
        return;
      }
      const addBtn = document.createElement("button");
      addBtn.type = "button";
      addBtn.className = compact ? "btn-mini" : "btn btn-primary";
      addBtn.textContent = "Add Friend";
      addBtn.onclick = async (e) => {
        e.stopPropagation();
        addBtn.disabled = true;
        const res = await setRelationship(tid, "friend_request");
        if (res) {
          const nextSt = res.status || "pending_sent";
          toast(nextSt === "friend" ? "You are now friends!" : "Friend request sent", "success");
          render(nextSt);
          if (onUpdated) await onUpdated(nextSt);
        } else {
          addBtn.disabled = false;
        }
      };
      wrap.appendChild(addBtn);
    }

    render();
    return wrap;
  }

  function invalidateMemberCache(convId = null) {
    if (convId === null) memberCache.clear();
    else memberCache.delete(Number(convId));
  }

  async function ensureConvMembers(convId) {
    const cid = Number(convId);
    if (!cid) return [];
    if (memberCache.has(cid)) return memberCache.get(cid);
    const conv = getConversations().find((x) => Number(x.id) === cid);
    if (conv && conv.type === "dm") {
      const list = [];
      const me = getCurrentUser();
      if (me) {
        list.push({
          user_id: me.id,
          username: me.username,
          display_name: me.display_name,
          display_label: me.display_name || me.username,
          nickname: "",
          avatar_color: me.avatar_color,
          avatar_data: me.avatar_data,
        });
      }
      if (conv.other_user) {
        list.push({
          user_id: conv.other_user.id,
          username: conv.other_user.username,
          display_name: conv.other_user.display_name,
          display_label: conv.other_user.display_label || conv.other_user.display_name,
          nickname: conv.other_user.nickname || "",
          avatar_color: conv.other_user.avatar_color,
          avatar_data: conv.other_user.avatar_data,
        });
      }
      memberCache.set(cid, list);
      return list;
    }
    try {
      const r = await apiFetch(`/v1/conversations/${cid}`);
      if (r.ok) {
        const g = await r.json();
        const mems = Array.isArray(g.members) ? g.members : [];
        memberCache.set(cid, mems);
        return mems;
      }
    } catch {}
    return [];
  }

  // --- Chat Organization & Message Requests Actions ---
  async function patchConvPreferences(convId, prefs) {
    const r = await apiFetch(`/v1/conversations/${convId}/preferences`, {
      method: "PATCH",
      body: JSON.stringify(prefs),
    });
    if (r.ok) {
      await refreshConversations();
      return await r.json();
    }
    const err = await r.json().catch(() => ({}));
    toast(err.detail || "Could not update conversation preferences", "error");
    return null;
  }

  async function deleteThreadForMe(convId) {
    const r = await apiFetch(`/v1/conversations/${convId}`, { method: "DELETE" });
    if (r.ok) {
      if (Number(getActiveConvId()) === Number(convId)) {
        showDetailPane("empty");
      }
      await Promise.all([refreshConversations(), refreshMessageRequests()]);
      toast("Conversation deleted for you", "info");
      return true;
    }
    const err = await r.json().catch(() => ({}));
    toast(err.detail || "Could not delete thread", "error");
    return false;
  }

  async function acceptRequest(convId) {
    const r = await apiFetch(`/v1/conversations/${convId}/accept`, { method: "POST" });
    if (r.ok) {
      await Promise.all([refreshConversations(), refreshMessageRequests()]);
      toast("Message request accepted", "success");
      await openConversation(convId);
      return true;
    }
    const err = await r.json().catch(() => ({}));
    toast(err.detail || "Could not accept request", "error");
    return false;
  }

  async function setRelationship(targetUserId, action) {
    const r = await apiFetch("/v1/relationships", {
      method: "POST",
      body: JSON.stringify({ target_user_id: Number(targetUserId), action }),
    });
    if (r.ok) {
      await Promise.all([refreshRelationships(), refreshConversations(), refreshMessageRequests(), refreshContacts()]);
      return await r.json();
    }
    const err = await r.json().catch(() => ({}));
    toast(err.detail || "Relationship action failed", "error");
    return null;
  }

  async function removeRelationship(targetUserId, kind = "all") {
    const r = await apiFetch(`/v1/relationships/${targetUserId}?kind=${encodeURIComponent(kind)}`, {
      method: "DELETE",
    });
    if (r.ok) {
      await Promise.all([refreshRelationships(), refreshConversations(), refreshMessageRequests(), refreshContacts()]);
      return true;
    }
    return false;
  }

  // --- Nicknames Modal (1:1 or Group) ---
  async function openNicknamesModal(conv) {
    if (!conv) return;
    const modal = document.getElementById("nicknames-modal");
    const listEl = document.getElementById("nick-list");
    if (!modal || !listEl) return;
    listEl.replaceChildren();
    const loading = document.createElement("div");
    loading.className = "muted";
    loading.textContent = "Loading participants...";
    listEl.appendChild(loading);
    modal.hidden = false;

    invalidateMemberCache(conv.id);
    const members = await ensureConvMembers(conv.id);
    listEl.replaceChildren();

    for (const m of members) {
      const row = document.createElement("div");
      row.className = "session-row";
      row.style.cssText = "flex-direction:column;align-items:stretch;gap:6px;";

      const top = document.createElement("div");
      top.style.cssText = "display:flex;align-items:center;gap:8px;";
      const av = document.createElement("span");
      av.className = "avatar-circle sm";
      applyAvatarEl(av, m);
      const who = document.createElement("strong");
      who.textContent = `${m.display_name || m.username} (@${m.username})`;
      top.append(av, who);

      const editRow = document.createElement("div");
      editRow.className = "pw-row";
      const inp = document.createElement("input");
      inp.type = "text";
      inp.maxLength = 30;
      inp.placeholder = `Nickname for ${m.display_name || m.username}...`;
      inp.value = m.nickname || "";
      const saveBtn = document.createElement("button");
      saveBtn.type = "button";
      saveBtn.className = "btn btn-primary";
      saveBtn.textContent = "Save";
      saveBtn.onclick = async () => {
        saveBtn.disabled = true;
        const r = await apiFetch(`/v1/conversations/${conv.id}/members/${m.user_id}`, {
          method: "PATCH",
          body: JSON.stringify({ nickname: inp.value.trim() }),
        });
        saveBtn.disabled = false;
        if (r.ok) {
          invalidateMemberCache(conv.id);
          await refreshConversations();
          updateConvHeader();
          toast("Nickname updated", "success");
        } else {
          const err = await r.json().catch(() => ({}));
          toast(err.detail || "Could not update nickname", "error");
        }
      };
      editRow.append(inp, saveBtn);
      row.append(top, editRow);
      listEl.appendChild(row);
    }
  }

  // --- Safety Report Modal ---
  function openReportModal({ targetUserId = null, conversationId = null, messageId = null, label = "this content" }) {
    const modal = document.getElementById("safety-report-modal");
    const lblEl = document.getElementById("srep-target-label");
    const reasonEl = document.getElementById("srep-reason");
    const detailsEl = document.getElementById("srep-details");
    const formEl = document.getElementById("srep-form");
    if (!modal || !formEl || !lblEl || !reasonEl || !detailsEl) return;

    lblEl.textContent = `Reporting ${label}`;
    reasonEl.value = "spam";
    detailsEl.value = "";
    formEl.onsubmit = async (e) => {
      e.preventDefault();
      const r = await apiFetch("/v1/reports", {
        method: "POST",
        body: JSON.stringify({
          target_user_id: targetUserId,
          conversation_id: conversationId,
          message_id: messageId,
          reason: reasonEl.value,
          details: detailsEl.value.trim(),
        }),
      });
      if (r.ok) {
        modal.hidden = true;
        toast("Report submitted for moderation review", "success");
      } else {
        const err = await r.json().catch(() => ({}));
        toast(err.detail || "Could not submit report", "error");
      }
    };
    modal.hidden = false;
  }

  // --- @mention Autocomplete & Rendering ---
  function closeMentionPopup() {
    const pop = document.getElementById("mention-autocomplete");
    if (pop) pop.hidden = true;
    mentionMatches = [];
    mentionTokenRange = null;
  }

  function insertSelectedMention(inp, item) {
    if (!inp || !mentionTokenRange || !item) return;
    const val = inp.value;
    const before = val.slice(0, mentionTokenRange.start);
    const after = val.slice(mentionTokenRange.end);
    const inserted = `@${item.username} `;
    inp.value = `${before}${inserted}${after}`;
    const pos = before.length + inserted.length;
    inp.setSelectionRange(pos, pos);
    pendingMentions.set(item.username.toLowerCase(), {
      user_id: Number(item.user_id),
      username: item.username,
    });
    closeMentionPopup();
    inp.dispatchEvent(new Event("input"));
    inp.focus();
  }

  async function handleMentionInput(inp, convId) {
    const pop = document.getElementById("mention-autocomplete");
    if (!pop || !inp || !convId) {
      closeMentionPopup();
      return;
    }
    const cursor = inp.selectionStart ?? inp.value.length;
    const head = inp.value.slice(0, cursor);
    const m = head.match(/(?:^|\s)(@[A-Za-z0-9_]{0,30})$/);
    if (!m) {
      closeMentionPopup();
      return;
    }
    const token = m[1];
    const start = head.length - token.length;
    const q = token.slice(1).toLowerCase();
    const members = await ensureConvMembers(convId);
    const me = getCurrentUser();
    const filtered = members.filter((u) => {
      if (me && Number(u.user_id) === Number(me.id)) return true;
      const hay = `${u.username} ${u.display_name} ${u.nickname || ""}`.toLowerCase();
      return !q || hay.includes(q);
    }).slice(0, 8);

    if (!filtered.length) {
      closeMentionPopup();
      return;
    }
    mentionMatches = filtered;
    mentionActiveIdx = 0;
    mentionTokenRange = { start, end: cursor };

    const renderPop = () => {
      pop.replaceChildren();
      mentionMatches.forEach((u, idx) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = `mention-item ${idx === mentionActiveIdx ? "active" : ""}`;
        const av = document.createElement("span");
        av.className = "avatar-circle sm";
        applyAvatarEl(av, u);
        const meta = document.createElement("span");
        meta.className = "mention-item-meta";
        const nm = document.createElement("strong");
        nm.textContent = u.display_label || u.display_name || u.username;
        const un = document.createElement("span");
        un.textContent = `@${u.username}`;
        meta.append(nm, un);
        btn.append(av, meta);
        btn.onmousedown = (ev) => {
          ev.preventDefault();
          insertSelectedMention(inp, u);
        };
        pop.appendChild(btn);
      });
      pop.hidden = false;
    };
    renderPop();
  }

  function handleMentionKeydown(e, inp) {
    const pop = document.getElementById("mention-autocomplete");
    if (!pop || pop.hidden || !mentionMatches.length) return false;
    if (e.key === "ArrowDown") {
      e.preventDefault();
      mentionActiveIdx = (mentionActiveIdx + 1) % mentionMatches.length;
      Array.from(pop.children).forEach((el, i) => el.classList.toggle("active", i === mentionActiveIdx));
      return true;
    }
    if (e.key === "ArrowUp") {
      e.preventDefault();
      mentionActiveIdx = (mentionActiveIdx - 1 + mentionMatches.length) % mentionMatches.length;
      Array.from(pop.children).forEach((el, i) => el.classList.toggle("active", i === mentionActiveIdx));
      return true;
    }
    if (e.key === "Enter" || e.key === "Tab") {
      e.preventDefault();
      insertSelectedMention(inp, mentionMatches[mentionActiveIdx]);
      return true;
    }
    if (e.key === "Escape") {
      e.preventDefault();
      closeMentionPopup();
      return true;
    }
    return false;
  }

  function extractMentionsForSend(convId, text) {
    const out = [];
    const seen = new Set();
    const cached = memberCache.get(Number(convId)) || [];
    const matches = String(text || "").matchAll(/(^|[^\w])@([A-Za-z0-9_]{2,32})/g);
    for (const m of matches) {
      const uname = m[2].toLowerCase();
      if (seen.has(uname)) continue;
      const hit = pendingMentions.get(uname) || cached.find((u) => String(u.username).toLowerCase() === uname);
      if (hit) {
        seen.add(uname);
        out.push({ user_id: Number(hit.user_id), username: hit.username });
      }
    }
    pendingMentions.clear();
    return out;
  }

  function renderTextWithMentions(parentEl, text, mentions, currentUser) {
    const str = String(text || "");
    const mentionUsernames = new Set(
      (Array.isArray(mentions) ? mentions : []).map((m) => String(m.username || "").toLowerCase())
    );
    const re = /(^|[^\w])(@[A-Za-z0-9_]{2,32})/g;
    let last = 0;
    let match;
    while ((match = re.exec(str)) !== null) {
      const lead = match[1];
      const tok = match[2];
      const tokStart = match.index + lead.length;
      if (tokStart > last) parentEl.appendChild(document.createTextNode(str.slice(last, tokStart)));
      const uname = tok.slice(1).toLowerCase();
      const isMe = Boolean(currentUser && String(currentUser.username || "").toLowerCase() === uname);
      if (mentionUsernames.size === 0 || mentionUsernames.has(uname) || isMe) {
        const span = document.createElement("span");
        span.className = `mention-chip ${isMe ? "mention-me" : ""}`;
        span.textContent = tok;
        parentEl.appendChild(span);
      } else {
        parentEl.appendChild(document.createTextNode(tok));
      }
      last = tokStart + tok.length;
    }
    if (last < str.length) parentEl.appendChild(document.createTextNode(str.slice(last)));
  }

  // --- Message Request Banner in Active Thread ---
  function renderRequestBanner(conv) {
    const banner = document.getElementById("conv-request-banner");
    const txtEl = document.getElementById("req-banner-text");
    const accBtn = document.getElementById("req-accept-btn");
    const delBtn = document.getElementById("req-delete-btn");
    const blkBtn = document.getElementById("req-block-btn");
    const compWrap = document.getElementById("conv-composer-wrap");
    if (!banner || !compWrap) return;

    const isReq = Boolean(conv && conv.is_request);
    banner.hidden = !isReq;
    if (!isReq) return;
    compWrap.hidden = true;
    const senderName = convDisplayName(conv);
    if (txtEl) txtEl.textContent = `${senderName} sent you a message request. They won't see Seen receipts until you accept.`;
    if (accBtn) accBtn.onclick = () => acceptRequest(conv.id);
    if (delBtn) delBtn.onclick = () => deleteThreadForMe(conv.id);
    if (blkBtn && conv.other_user) {
      blkBtn.onclick = async () => {
        await setRelationship(conv.other_user.id, "block");
        await deleteThreadForMe(conv.id);
      };
    }
  }

  // --- People Tab: Friends, Requests, Message Requests, Groups, Safety ---
  function renderPeopleView(wrap, query) {
    if (!wrap) return;
    wrap.replaceChildren();
    const q = String(query || "").trim().toLowerCase();

    // 1. Message Requests Card
    const mrCard = document.createElement("div");
    mrCard.className = "sub-card";
    const mrHead = document.createElement("div");
    mrHead.style.cssText = "display:flex;justify-content:space-between;align-items:center;";
    const mrTitle = document.createElement("strong");
    mrTitle.textContent = "Message Requests";
    const mrBadge = document.createElement("span");
    mrBadge.className = `badge ${messageRequests.length ? "badge-primary" : ""}`;
    mrBadge.textContent = String(messageRequests.length);
    mrHead.append(mrTitle, mrBadge);
    mrCard.appendChild(mrHead);

    if (!messageRequests.length) {
      const none = document.createElement("span");
      none.className = "muted";
      none.style.fontSize = "12px";
      none.textContent = "No pending message requests.";
      mrCard.appendChild(none);
    } else {
      for (const req of messageRequests) {
        const card = document.createElement("div");
        card.className = "request-card";
        const top = document.createElement("div");
        top.style.cssText = "display:flex;align-items:center;gap:8px;cursor:pointer;";
        const av = document.createElement("span");
        av.className = "avatar-circle sm";
        applyAvatarEl(av, req.other_user || req);
        const info = document.createElement("div");
        info.style.cssText = "flex:1;min-width:0;";
        const nm = document.createElement("strong");
        nm.textContent = convDisplayName(req);
        const prev = document.createElement("div");
        prev.className = "muted";
        prev.style.cssText = "font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;";
        prev.textContent = req.last_message ? req.last_message.text : "Wants to message you";
        info.append(nm, prev);
        top.append(av, info);
        top.onclick = () => openConversation(req.id);

        const acts = document.createElement("div");
        acts.className = "friend-row-acts";
        const aBtn = document.createElement("button");
        aBtn.type = "button"; aBtn.className = "btn-mini"; aBtn.textContent = "Accept";
        aBtn.onclick = () => acceptRequest(req.id);
        const dBtn = document.createElement("button");
        dBtn.type = "button"; dBtn.className = "btn btn-ghost"; dBtn.textContent = "Delete";
        dBtn.onclick = () => deleteThreadForMe(req.id);
        const bBtn = document.createElement("button");
        bBtn.type = "button"; bBtn.className = "btn btn-danger"; bBtn.textContent = "Block";
        bBtn.onclick = async () => {
          if (req.other_user) await setRelationship(req.other_user.id, "block");
          await deleteThreadForMe(req.id);
        };
        acts.append(aBtn, dBtn, bBtn);
        card.append(top, acts);
        mrCard.appendChild(card);
      }
    }
    wrap.appendChild(mrCard);

    // 2. Friend Requests Card
    const inc = relationships.pending_received || [];
    const sent = relationships.pending_sent || [];
    const frCard = document.createElement("div");
    frCard.className = "sub-card";
    const frHead = document.createElement("div");
    frHead.style.cssText = "display:flex;justify-content:space-between;align-items:center;";
    const frTitle = document.createElement("strong");
    frTitle.textContent = "Friend Requests";
    const frBadge = document.createElement("span");
    frBadge.className = `badge ${inc.length ? "badge-primary" : ""}`;
    frBadge.textContent = String(inc.length);
    frHead.append(frTitle, frBadge);
    frCard.appendChild(frHead);

    if (!inc.length && !sent.length) {
      const none = document.createElement("span");
      none.className = "muted"; none.style.fontSize = "12px";
      none.textContent = "No pending friend requests.";
      frCard.appendChild(none);
    } else {
      for (const u of inc) {
        const row = document.createElement("div");
        row.className = "request-card";
        const top = document.createElement("div");
        top.style.cssText = "display:flex;align-items:center;gap:8px;";
        const av = document.createElement("span");
        av.className = "avatar-circle sm";
        applyAvatarEl(av, u);
        const info = document.createElement("div");
        info.style.cssText = "flex:1;min-width:0;";
        const nm = document.createElement("strong");
        nm.textContent = u.display_name || u.username;
        const sub = document.createElement("div");
        sub.className = "muted";
        sub.style.fontSize = "12px";
        sub.textContent = `@${u.username}`;
        info.append(nm, sub);
        top.append(av, info);

        const acts = document.createElement("div");
        acts.className = "friend-row-acts";
        const acc = document.createElement("button");
        acc.type = "button"; acc.className = "btn-mini"; acc.textContent = "Confirm";
        acc.onclick = async () => {
          const res = await setRelationship(u.user_id, "accept");
          if (res) toast(`You and ${u.display_name || u.username} are now friends`, "success");
        };
        const dec = document.createElement("button");
        dec.type = "button"; dec.className = "btn btn-ghost"; dec.textContent = "Decline";
        dec.onclick = () => setRelationship(u.user_id, "decline");
        acts.append(acc, dec);
        row.append(top, acts);
        frCard.appendChild(row);
      }
      for (const u of sent) {
        const row = document.createElement("div");
        row.className = "session-row";
        const nm = document.createElement("span");
        nm.textContent = `Sent to ${u.display_name} (@${u.username})`;
        const can = document.createElement("button");
        can.type = "button"; can.className = "btn btn-ghost"; can.textContent = "Cancel";
        can.onclick = () => setRelationship(u.user_id, "cancel");
        row.append(nm, can);
        frCard.appendChild(row);
      }
    }
    wrap.appendChild(frCard);

    // 3. Groups & Communities Card
    const commCard = document.createElement("div");
    commCard.className = "sub-card";
    const commHead = document.createElement("div");
    commHead.style.cssText = "display:flex;justify-content:space-between;align-items:center;";
    const commTitle = document.createElement("strong");
    commTitle.textContent = "Groups & Communities";
    const newGrpBtn = document.createElement("button");
    newGrpBtn.type = "button"; newGrpBtn.className = "btn-mini"; newGrpBtn.textContent = "+ Group";
    newGrpBtn.onclick = () => openCreateGroupWizard();
    commHead.append(commTitle, newGrpBtn);
    commCard.appendChild(commHead);

    const groups = getConversations().filter((c) => c.type === "group" && (!q || convDisplayName(c).toLowerCase().includes(q)));
    if (!groups.length) {
      const ge = document.createElement("span");
      ge.className = "muted"; ge.style.fontSize = "12px";
      ge.textContent = "No groups yet.";
      commCard.appendChild(ge);
    } else {
      for (const g of groups) {
        const gRow = document.createElement("button");
        gRow.type = "button";
        gRow.className = "chat-list-row";
        const av = document.createElement("span");
        av.className = "avatar-circle";
        applyAvatarEl(av, g);
        const info = document.createElement("div");
        info.style.cssText = "flex:1;min-width:0;";
        const nm = document.createElement("strong");
        nm.textContent = convDisplayName(g);
        const sub = document.createElement("div");
        sub.className = "muted"; sub.style.fontSize = "12px";
        sub.textContent = `${g.member_count || 0} members`;
        info.append(nm, sub);
        gRow.append(av, info);
        gRow.onclick = () => openConversation(g.id);
        commCard.appendChild(gRow);
      }
    }
    wrap.appendChild(commCard);

    // 4. Friends & Contacts Card
    const friendsList = relationships.friends || [];
    const contacts = getContacts();
    const seen = new Set();
    const combined = [];
    for (const f of friendsList) { seen.add(f.user_id); combined.push({ ...f, relKind: "friend" }); }
    for (const c of contacts) { if (!seen.has(c.user_id)) combined.push({ ...c, relKind: "contact" }); }

    const ctCard = document.createElement("div");
    ctCard.className = "sub-card";
    const ctTitle = document.createElement("strong");
    ctTitle.textContent = `Friends & Contacts (${combined.length})`;
    ctCard.appendChild(ctTitle);
    const filtered = combined.filter((ct) => !q || `${ct.display_label || ct.display_name} ${ct.username}`.toLowerCase().includes(q));
    if (!filtered.length) {
      const ce = document.createElement("span");
      ce.className = "muted"; ce.style.fontSize = "12px";
      ce.textContent = q ? "No matching people." : "Use ✎ to find people or send friend requests.";
      ctCard.appendChild(ce);
    } else {
      for (const ct of filtered) {
        const row = document.createElement("div");
        row.className = "chat-list-row";
        const avWrap = document.createElement("div");
        avWrap.className = "avatar-wrap";
        const av = document.createElement("span");
        av.className = "avatar-circle";
        applyAvatarEl(av, ct);
        avWrap.appendChild(av);
        if (ct.online) {
          const dot = document.createElement("span");
          dot.className = "avatar-online-dot";
          avWrap.appendChild(dot);
        }
        const info = document.createElement("div");
        info.style.cssText = "flex:1;min-width:0;";
        const nm = document.createElement("strong");
        nm.textContent = ct.display_label || ct.display_name;
        const sub = document.createElement("div");
        sub.className = "muted"; sub.style.fontSize = "12px";
        sub.textContent = `@${ct.username}`;
        info.append(nm, sub);
        info.onclick = async () => {
          const r = await apiFetch("/v1/conversations", {
            method: "POST",
            body: JSON.stringify({ type: "direct", user_id: ct.user_id }),
          });
          if (r.ok) {
            const dm = await r.json();
            await refreshConversations();
            openConversation(dm.id);
          } else {
            const err = await r.json().catch(() => ({}));
            toast(err.detail || "Cannot start chat", "error");
          }
        };
        const acts = document.createElement("div");
        acts.className = "friend-row-acts";
        const resBtn = document.createElement("button");
        resBtn.type = "button"; resBtn.className = "btn btn-ghost"; resBtn.textContent = "Restrict";
        resBtn.onclick = (e) => { e.stopPropagation(); setRelationship(ct.user_id, "restrict"); };
        const rmBtn = document.createElement("button");
        rmBtn.type = "button"; rmBtn.className = "btn btn-ghost"; rmBtn.textContent = "Remove";
        rmBtn.onclick = async (e) => {
          e.stopPropagation();
          if (ct.relKind === "friend") await removeRelationship(ct.user_id, "friend");
          await apiFetch(`/api/contacts/${ct.user_id}`, { method: "DELETE" });
          toast("Removed", "info");
          refreshContacts();
        };
        acts.append(resBtn, rmBtn);
        row.append(avWrap, info, acts);
        ctCard.appendChild(row);
      }
    }
    wrap.appendChild(ctCard);

    // 5. Restricted & Blocked Card
    const restricted = relationships.restricted || [];
    const blocked = relationships.blocked || [];
    if (restricted.length || blocked.length) {
      const safCard = document.createElement("div");
      safCard.className = "sub-card";
      const safH = document.createElement("strong");
      safH.textContent = "Restricted & Blocked";
      safCard.appendChild(safH);
      for (const u of restricted) {
        const row = document.createElement("div");
        row.className = "session-row";
        row.appendChild(document.createTextNode(`Restricted: @${u.username}`));
        const btn = document.createElement("button");
        btn.type = "button"; btn.className = "btn"; btn.textContent = "Unrestrict";
        btn.onclick = () => setRelationship(u.user_id, "unrestrict");
        row.appendChild(btn);
        safCard.appendChild(row);
      }
      for (const u of blocked) {
        const row = document.createElement("div");
        row.className = "session-row";
        row.appendChild(document.createTextNode(`Blocked: @${u.username}`));
        const btn = document.createElement("button");
        btn.type = "button"; btn.className = "btn"; btn.textContent = "Unblock";
        btn.onclick = () => setRelationship(u.user_id, "unblock");
        row.appendChild(btn);
        safCard.appendChild(row);
      }
      wrap.appendChild(safCard);
    }
  }

  return {
    refreshRelationships,
    refreshMessageRequests,
    updatePeopleBadge,
    getRelationshipStatusForUser,
    createFriendActionControls,
    getRelationshipsState: () => relationships,
    getMessageRequests: () => messageRequests,
    invalidateMemberCache,
    ensureConvMembers,
    patchConvPreferences,
    deleteThreadForMe,
    acceptRequest,
    setRelationship,
    removeRelationship,
    openNicknamesModal,
    openReportModal,
    handleMentionInput,
    handleMentionKeydown,
    closeMentionPopup,
    extractMentionsForSend,
    renderTextWithMentions,
    renderRequestBanner,
    renderPeopleView,
  };
}
