/**
 * Step 6: Modular WebRTC Voice & Video Calling Controller (1:1 & Group Mesh).
 * - Signaling over WebSocket v2 (call:invite/created/accept/accepted/reject/end/ended/sdp/ice/media_state)
 * - One-tap Audio <-> Video switch with live SDP renegotiation
 * - Mute mic, Camera flip, Screen Share (replaceTrack), Speaker output (setSinkId),
 *   Noise Suppression toggle, optional Background Blur Canvas pipeline,
 *   Draggable Floating Mini-Call PiP + native requestPictureInPicture()
 * - Strict hardware cleanup: ALWAYS stops all MediaStreamTracks & closes all RTCPeerConnections
 * - Call History tab & In-Chat Call Summary cards with one-tap "Call back"
 *
 * Security: Zero unsafe innerHTML with raw user strings.
 */

const DEFAULT_ICE_SERVERS = [
  { urls: "stun:stun.l.google.com:19302" },
  { urls: "stun:stun1.l.google.com:19302" },
];

function fmtCallTimer(sec) {
  const s = Math.max(0, Math.floor(Number(sec || 0)));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
  return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
}

export function createCallingController(deps) {
  const {
    apiFetch,
    toast,
    getWs,
    getCurrentUser,
    getContacts,
    applyAvatarEl,
    onCallsUpdated,
  } = deps;

  let iceServers = DEFAULT_ICE_SERVERS;
  let iceLoaded = false;

  // Active call state
  let activeCall = null; // { call_id, conversation_id, conv_type, call_type, conv_title, status, initiator_id, answered_at, peer_cards, participants, media_states }
  let pendingInvite = null;
  let localStream = null; // current outgoing audio + (camera|screen|blur) video
  let rawCamStream = null; // underlying camera stream (kept during screen share / blur)
  let screenStream = null;
  let blurStream = null;
  let blurRafId = null;
  let audioMuted = false;
  let videoEnabled = false;
  let screenSharing = false;
  let blurEnabled = false;
  let noiseSuppression = true;
  let speakerIndex = 0;
  let camDeviceIndex = 0;
  let facingMode = "user";
  let callTimerId = null;
  let minimized = false;

  // Peer connections & remote streams keyed by remote user_id (number)
  const pcs = new Map();
  const remoteStreams = new Map();
  const iceCandidateQueues = new Map(); // uid -> RTCIceCandidateInit[]

  // Ringtone state (Web Audio synthesizer, safe with autoplay limits)
  let ringCtx = null;
  let ringInterval = null;

  async function ensureIceConfig() {
    if (iceLoaded) return iceServers;
    try {
      const r = await apiFetch("/v1/rtc/config");
      if (r.ok) {
        const d = await r.json();
        if (Array.isArray(d.iceServers) && d.iceServers.length) iceServers = d.iceServers;
        iceLoaded = true;
      }
    } catch {}
    return iceServers;
  }

  function startRingtone(kind = "incoming") {
    stopRingtone();
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return;
      ringCtx = new AudioCtx();
      const beep = () => {
        if (!ringCtx) return;
        const now = ringCtx.currentTime;
        const osc = ringCtx.createOscillator();
        const gain = ringCtx.createGain();
        osc.type = "sine";
        osc.frequency.setValueAtTime(kind === "incoming" ? 520 : 440, now);
        if (kind === "incoming") osc.frequency.setValueAtTime(660, now + 0.18);
        gain.gain.setValueAtTime(0.001, now);
        gain.gain.exponentialRampToValueAtTime(0.06, now + 0.04);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.5);
        osc.connect(gain);
        gain.connect(ringCtx.destination);
        osc.start(now);
        osc.stop(now + 0.55);
      };
      beep();
      ringInterval = setInterval(beep, kind === "incoming" ? 2000 : 2800);
    } catch {}
  }

  function stopRingtone() {
    if (ringInterval) { clearInterval(ringInterval); ringInterval = null; }
    if (ringCtx) { ringCtx.close().catch(() => {}); ringCtx = null; }
  }

  function sendWs(payload) {
    const ws = getWs();
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(payload));
      return true;
    }
    return false;
  }

  function broadcastMediaState() {
    if (!activeCall) return;
    sendWs({
      type: "call:media_state",
      call_id: activeCall.call_id,
      audio_muted: audioMuted,
      video_enabled: videoEnabled,
      screen_sharing: screenSharing,
    });
  }

  function stopStreamTracks(stream) {
    if (!stream) return;
    try { stream.getTracks().forEach((t) => { try { t.stop(); } catch {} }); } catch {}
  }

  function stopBlurPipeline() {
    if (blurRafId) { cancelAnimationFrame(blurRafId); blurRafId = null; }
    stopStreamTracks(blurStream);
    blurStream = null;
  }

  function teardownCall(hideIncoming = true) {
    stopRingtone();
    if (callTimerId) { clearInterval(callTimerId); callTimerId = null; }
    stopBlurPipeline();
    for (const pc of pcs.values()) {
      try { pc.close(); } catch {}
    }
    pcs.clear();
    remoteStreams.clear();
    iceCandidateQueues.clear();
    stopStreamTracks(screenStream); screenStream = null;
    stopStreamTracks(rawCamStream); rawCamStream = null;
    stopStreamTracks(localStream); localStream = null;

    audioMuted = false;
    videoEnabled = false;
    screenSharing = false;
    blurEnabled = false;
    minimized = false;
    activeCall = null;
    if (hideIncoming) {
      pendingInvite = null;
      const inc = document.getElementById("incoming-call-modal");
      if (inc) inc.hidden = true;
    }

    const overlay = document.getElementById("call-overlay");
    if (overlay) {
      overlay.hidden = true;
      overlay.classList.remove("minimized");
      overlay.style.left = "";
      overlay.style.top = "";
      overlay.style.right = "";
      overlay.style.bottom = "";
    }
    const localVid = document.getElementById("call-local-video");
    if (localVid) localVid.srcObject = null;
    const grid = document.getElementById("call-remote-grid");
    if (grid) grid.replaceChildren();
  }

  async function acquireLocalMedia(wantVideo) {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      toast("Microphone/Camera unavailable (requires HTTPS or localhost).", "warning");
      return null;
    }
    const constraints = {
      audio: {
        echoCancellation: true,
        autoGainControl: true,
        noiseSuppression,
      },
      video: wantVideo ? { facingMode } : false,
    };
    try {
      const st = await navigator.mediaDevices.getUserMedia(constraints);
      if (wantVideo) rawCamStream = st;
      return st;
    } catch {
      if (wantVideo) {
        toast("Camera unavailable — joining with audio only.", "warning");
        try {
          return await navigator.mediaDevices.getUserMedia({ audio: constraints.audio, video: false });
        } catch {}
      }
      toast("Microphone permission denied.", "error");
      return null;
    }
  }

  function currentOutgoingVideoTrack() {
    if (screenStream && screenStream.getVideoTracks()[0]?.readyState === "live") {
      return screenStream.getVideoTracks()[0];
    }
    if (blurEnabled && blurStream && blurStream.getVideoTracks()[0]?.readyState === "live") {
      return blurStream.getVideoTracks()[0];
    }
    if (rawCamStream && rawCamStream.getVideoTracks()[0]?.readyState === "live") {
      return rawCamStream.getVideoTracks()[0];
    }
    return localStream?.getVideoTracks()[0] || null;
  }

  async function replaceVideoTrackAcrossPeers(newTrack) {
    for (const [peerUid, pc] of pcs.entries()) {
      const sender = pc.getSenders().find((s) => s.track && s.track.kind === "video");
      if (sender) {
        try { await sender.replaceTrack(newTrack); } catch {}
      } else if (newTrack && localStream) {
        try {
          pc.addTrack(newTrack, localStream);
          const offer = await pc.createOffer();
          await pc.setLocalDescription(offer);
          sendWs({
            type: "call:sdp",
            call_id: activeCall.call_id,
            target_user_id: peerUid,
            sdp: { type: offer.type, sdp: offer.sdp },
          });
        } catch {}
      }
    }
    const localVid = document.getElementById("call-local-video");
    const localPip = document.getElementById("call-local-pip");
    if (localVid) {
      localVid.srcObject = newTrack ? new MediaStream([newTrack]) : null;
    }
    if (localPip) localPip.hidden = !newTrack;
  }

  async function createPeerConnection(peerUid, isInitiator) {
    if (pcs.has(peerUid)) return pcs.get(peerUid);
    const servers = await ensureIceConfig();
    const pc = new RTCPeerConnection({ iceServers: servers });
    pcs.set(peerUid, pc);

    // Attach current local audio & video tracks
    if (localStream) {
      for (const t of localStream.getAudioTracks()) {
        pc.addTrack(t, localStream);
      }
    }
    const vTrack = currentOutgoingVideoTrack();
    if (vTrack && videoEnabled) {
      pc.addTrack(vTrack, localStream || new MediaStream([vTrack]));
    }

    pc.onicecandidate = (ev) => {
      if (ev.candidate && activeCall) {
        sendWs({
          type: "call:ice",
          call_id: activeCall.call_id,
          target_user_id: peerUid,
          candidate: ev.candidate.toJSON ? ev.candidate.toJSON() : {
            candidate: ev.candidate.candidate,
            sdpMid: ev.candidate.sdpMid,
            sdpMLineIndex: ev.candidate.sdpMLineIndex,
          },
        });
      }
    };

    pc.ontrack = (ev) => {
      let stream = remoteStreams.get(peerUid);
      if (!stream) {
        stream = new MediaStream();
        remoteStreams.set(peerUid, stream);
      }
      if (!stream.getTracks().some((tr) => tr.id === ev.track.id)) {
        stream.addTrack(ev.track);
      }
      renderCallOverlay();
    };

    pc.onconnectionstatechange = () => {
      if (pc.connectionState === "failed") {
        toast("WebRTC peer connection failed — check network or TURN config.", "warning");
      }
    };

    if (isInitiator && activeCall) {
      try {
        const offer = await pc.createOffer();
        await pc.setLocalDescription(offer);
        sendWs({
          type: "call:sdp",
          call_id: activeCall.call_id,
          target_user_id: peerUid,
          sdp: { type: offer.type, sdp: offer.sdp },
        });
      } catch {}
    }
    return pc;
  }

  function updateCallStatusTimer() {
    const statusEl = document.getElementById("call-status-text");
    if (!statusEl || !activeCall) return;
    if (activeCall.status === "ringing") {
      statusEl.textContent = "Ringing...";
    } else if (activeCall.answered_at) {
      const elapsed = Math.floor(Date.now() / 1000) - Number(activeCall.answered_at);
      statusEl.textContent = fmtCallTimer(elapsed);
    } else {
      statusEl.textContent = "Connecting...";
    }
  }

  function syncControlButtons() {
    const micB = document.getElementById("call-ctrl-mic");
    const vidB = document.getElementById("call-ctrl-video");
    const scrB = document.getElementById("call-ctrl-screen");
    const blurB = document.getElementById("call-ctrl-blur");
    const nsB = document.getElementById("call-ctrl-ns");
    const minB = document.getElementById("call-ctrl-min");
    if (micB) {
      micB.textContent = audioMuted ? "🔇" : "🎤";
      micB.classList.toggle("danger-off", audioMuted);
    }
    if (vidB) {
      vidB.textContent = videoEnabled ? "📹" : "🚫";
      vidB.classList.toggle("active", videoEnabled);
    }
    if (scrB) scrB.classList.toggle("active", screenSharing);
    if (blurB) blurB.classList.toggle("active", blurEnabled);
    if (nsB) nsB.classList.toggle("active", noiseSuppression);
    if (minB) minB.textContent = minimized ? "⤢" : "⤡";
  }

  function renderCallOverlay() {
    const overlay = document.getElementById("call-overlay");
    if (!overlay || !activeCall) return;
    overlay.hidden = false;
    overlay.classList.toggle("minimized", minimized);

    const titleEl = document.getElementById("call-title-text");
    if (titleEl) titleEl.textContent = activeCall.conv_title || "Call";
    updateCallStatusTimer();
    syncControlButtons();

    const grid = document.getElementById("call-remote-grid");
    if (!grid) return;
    grid.replaceChildren();

    const me = getCurrentUser();
    const myId = me ? Number(me.id) : -1;
    const remoteUids = (activeCall.participants || []).filter((uid) => Number(uid) !== myId);
    const displayUids = remoteUids.length
      ? remoteUids
      : Object.keys(activeCall.peer_cards || {}).map(Number).filter((uid) => uid !== myId);

    const count = Math.max(1, displayUids.length);
    grid.className = `call-grid peers-${Math.min(4, count)}`;

    for (const rUid of displayUids) {
      const card = (activeCall.peer_cards || {})[String(rUid)] || { id: rUid, display_name: "Participant", username: "user" };
      const mState = (activeCall.media_states || {})[String(rUid)] || {};
      const rStream = remoteStreams.get(Number(rUid));
      const hasLiveVideo = Boolean(
        rStream &&
        rStream.getVideoTracks().some((t) => t.readyState === "live" && t.enabled) &&
        (mState.video_enabled !== false || mState.screen_sharing)
      );

      const tile = document.createElement("div");
      tile.className = "call-tile";
      tile.dataset.peerUid = String(rUid);

      if (rStream) {
        const vid = document.createElement("video");
        vid.autoplay = true;
        vid.playsInline = true;
        vid.srcObject = rStream;
        vid.style.opacity = hasLiveVideo ? "1" : "0";
        tile.appendChild(vid);
      }

      if (!hasLiveVideo) {
        const avWrap = document.createElement("div");
        avWrap.className = "call-tile-avatar-wrap";
        const ring = document.createElement("div");
        ring.className = `call-avatar-ring ${activeCall.status === "ringing" ? "pulsing" : ""}`;
        const av = document.createElement("span");
        av.className = "avatar-circle lg";
        applyAvatarEl(av, card);
        ring.appendChild(av);
        avWrap.appendChild(ring);
        tile.appendChild(avWrap);
      }

      const bRow = document.createElement("div");
      bRow.className = "call-tile-badge-row";
      const nm = document.createElement("span");
      nm.className = "call-tile-name";
      nm.textContent = card.display_name || card.username || "User";
      const flags = document.createElement("div");
      flags.className = "call-tile-flags";
      if (mState.audio_muted) {
        const f = document.createElement("span");
        f.className = "call-flag-pill";
        f.textContent = "🔇";
        flags.appendChild(f);
      }
      if (mState.screen_sharing) {
        const f = document.createElement("span");
        f.className = "call-flag-pill";
        f.textContent = "🖥️";
        flags.appendChild(f);
      }
      bRow.append(nm, flags);
      tile.appendChild(bRow);
      grid.appendChild(tile);
    }

    const localPip = document.getElementById("call-local-pip");
    const localVid = document.getElementById("call-local-video");
    const outV = currentOutgoingVideoTrack();
    if (localPip && localVid) {
      localPip.hidden = !(videoEnabled && outV);
      if (videoEnabled && outV) {
        const curTrackId = localVid.srcObject?.getVideoTracks?.()[0]?.id;
        if (curTrackId !== outV.id) localVid.srcObject = new MediaStream([outV]);
      } else {
        localVid.srcObject = null;
      }
    }
  }

  async function startCall(convId, callType = "audio", titleHint = "Call") {
    if (activeCall) { toast("Already in a call.", "warning"); return; }
    if (!getWs() || getWs().readyState !== WebSocket.OPEN) {
      toast("Offline — cannot place call.", "error");
      return;
    }
    await ensureIceConfig();
    const wantVideo = callType === "video";
    localStream = await acquireLocalMedia(wantVideo);
    if (!localStream) return;
    audioMuted = false;
    videoEnabled = Boolean(wantVideo && localStream.getVideoTracks().length);
    screenSharing = false;
    blurEnabled = false;
    minimized = false;

    activeCall = {
      call_id: null,
      conversation_id: Number(convId),
      call_type: wantVideo ? "video" : "audio",
      conv_title: titleHint,
      status: "ringing",
      participants: [Number(getCurrentUser()?.id || 0)],
      peer_cards: {},
      media_states: {},
      answered_at: null,
    };
    renderCallOverlay();
    startRingtone("outgoing");
    sendWs({ type: "call:invite", conversation_id: Number(convId), call_type: callType });
  }

  async function acceptIncomingCall(mode = "audio") {
    if (!pendingInvite) return;
    const inv = pendingInvite;
    pendingInvite = null;
    stopRingtone();
    document.getElementById("incoming-call-modal").hidden = true;

    const wantVideo = mode === "video";
    localStream = await acquireLocalMedia(wantVideo);
    if (!localStream) {
      sendWs({ type: "call:reject", call_id: inv.call_id, reason: "media_unavailable" });
      return;
    }
    audioMuted = false;
    videoEnabled = Boolean(wantVideo && localStream.getVideoTracks().length);
    screenSharing = false;
    blurEnabled = false;
    minimized = false;

    activeCall = {
      call_id: inv.call_id,
      conversation_id: inv.conversation_id,
      conv_type: inv.conv_type,
      call_type: inv.call_type,
      conv_title: inv.conv_title || inv.caller?.display_name || "Call",
      status: "ongoing",
      participants: [Number(getCurrentUser()?.id || 0)],
      peer_cards: inv.peer_cards || {},
      media_states: {},
      answered_at: Math.floor(Date.now() / 1000),
    };
    if (callTimerId) clearInterval(callTimerId);
    callTimerId = setInterval(updateCallStatusTimer, 1000);
    renderCallOverlay();
    sendWs({ type: "call:accept", call_id: inv.call_id, call_type: wantVideo ? "video" : "audio" });
  }

  function declineIncomingCall() {
    if (!pendingInvite) return;
    const inv = pendingInvite;
    pendingInvite = null;
    stopRingtone();
    document.getElementById("incoming-call-modal").hidden = true;
    sendWs({ type: "call:reject", call_id: inv.call_id, reason: "declined" });
  }

  function endActiveCall() {
    if (activeCall && activeCall.call_id) {
      sendWs({ type: "call:end", call_id: activeCall.call_id });
    }
    teardownCall(true);
    if (onCallsUpdated) onCallsUpdated();
  }

  async function toggleMute() {
    audioMuted = !audioMuted;
    if (localStream) {
      localStream.getAudioTracks().forEach((t) => { t.enabled = !audioMuted; });
    }
    syncControlButtons();
    broadcastMediaState();
  }

  async function toggleVideoSwitch() {
    if (!activeCall) return;
    if (videoEnabled) {
      // Turn off camera cleanly without dropping call
      videoEnabled = false;
      stopBlurPipeline();
      blurEnabled = false;
      if (!screenSharing && rawCamStream) {
        rawCamStream.getVideoTracks().forEach((t) => { try { t.stop(); } catch {} });
        rawCamStream = null;
      }
      await replaceVideoTrackAcrossPeers(screenSharing ? screenStream?.getVideoTracks()[0] : null);
      renderCallOverlay();
      broadcastMediaState();
      return;
    }
    // One-tap Audio -> Video upgrade + renegotiation
    try {
      const vStream = await navigator.mediaDevices.getUserMedia({ video: { facingMode } });
      rawCamStream = vStream;
      const vTrack = vStream.getVideoTracks()[0];
      if (!localStream) localStream = new MediaStream();
      localStream.getVideoTracks().forEach((old) => localStream.removeTrack(old));
      localStream.addTrack(vTrack);
      videoEnabled = true;
      await replaceVideoTrackAcrossPeers(vTrack);
      renderCallOverlay();
      broadcastMediaState();
    } catch {
      toast("Could not access camera.", "error");
    }
  }

  async function flipCamera() {
    if (!videoEnabled) return;
    try {
      const devices = (await navigator.mediaDevices.enumerateDevices()).filter((d) => d.kind === "videoinput");
      let constraints;
      if (devices.length > 1) {
        camDeviceIndex = (camDeviceIndex + 1) % devices.length;
        constraints = { video: { deviceId: { exact: devices[camDeviceIndex].deviceId } } };
      } else {
        facingMode = facingMode === "user" ? "environment" : "user";
        constraints = { video: { facingMode } };
      }
      const nextStream = await navigator.mediaDevices.getUserMedia(constraints);
      const nextTrack = nextStream.getVideoTracks()[0];
      stopStreamTracks(rawCamStream);
      rawCamStream = nextStream;
      if (!screenSharing) {
        if (blurEnabled) await enableBlurPipeline();
        else await replaceVideoTrackAcrossPeers(nextTrack);
      }
      toast("Camera switched", "info");
    } catch {
      toast("Could not switch camera.", "warning");
    }
  }

  async function toggleScreenShare() {
    if (!activeCall) return;
    if (screenSharing) {
      stopStreamTracks(screenStream);
      screenStream = null;
      screenSharing = false;
      const restore = blurEnabled && blurStream ? blurStream.getVideoTracks()[0] : rawCamStream?.getVideoTracks()[0] || null;
      await replaceVideoTrackAcrossPeers(videoEnabled ? restore : null);
      renderCallOverlay();
      broadcastMediaState();
      return;
    }
    if (!navigator.mediaDevices?.getDisplayMedia) {
      toast("Screen sharing is not supported in this browser.", "warning");
      return;
    }
    try {
      screenStream = await navigator.mediaDevices.getDisplayMedia({ video: true });
      const sTrack = screenStream.getVideoTracks()[0];
      sTrack.onended = () => { if (screenSharing) toggleScreenShare(); };
      screenSharing = true;
      await replaceVideoTrackAcrossPeers(sTrack);
      renderCallOverlay();
      broadcastMediaState();
    } catch {
      toast("Screen sharing cancelled.", "info");
    }
  }

  async function enableBlurPipeline() {
    const srcTrack = rawCamStream?.getVideoTracks()[0];
    if (!srcTrack) { toast("Enable camera first to use background blur.", "info"); return false; }
    try {
      const hiddenVid = document.createElement("video");
      hiddenVid.muted = true;
      hiddenVid.playsInline = true;
      hiddenVid.srcObject = new MediaStream([srcTrack]);
      await hiddenVid.play();
      const canvas = document.createElement("canvas");
      canvas.width = hiddenVid.videoWidth || 640;
      canvas.height = hiddenVid.videoHeight || 480;
      const c2d = canvas.getContext("2d");
      if (!c2d || typeof canvas.captureStream !== "function") {
        toast("Background blur is unavailable in this browser.", "warning");
        return false;
      }
      const draw = () => {
        if (!blurEnabled) return;
        c2d.save();
        c2d.filter = "blur(10px)";
        c2d.drawImage(hiddenVid, 0, 0, canvas.width, canvas.height);
        c2d.filter = "none";
        // Soft center focus vignette simulating portrait background blur
        c2d.beginPath();
        c2d.ellipse(canvas.width / 2, canvas.height / 2, canvas.width * 0.34, canvas.height * 0.44, 0, 0, Math.PI * 2);
        c2d.clip();
        c2d.drawImage(hiddenVid, 0, 0, canvas.width, canvas.height);
        c2d.restore();
        blurRafId = requestAnimationFrame(draw);
      };
      blurEnabled = true;
      draw();
      blurStream = canvas.captureStream(24);
      const bTrack = blurStream.getVideoTracks()[0];
      if (!screenSharing) await replaceVideoTrackAcrossPeers(bTrack);
      return true;
    } catch {
      blurEnabled = false;
      toast("Background blur fallback unavailable.", "warning");
      return false;
    }
  }

  async function toggleBlur() {
    if (blurEnabled) {
      blurEnabled = false;
      stopBlurPipeline();
      if (!screenSharing && videoEnabled) {
        await replaceVideoTrackAcrossPeers(rawCamStream?.getVideoTracks()[0] || null);
      }
    } else {
      await enableBlurPipeline();
    }
    syncControlButtons();
  }

  async function toggleNoiseSuppression() {
    noiseSuppression = !noiseSuppression;
    const aTrack = localStream?.getAudioTracks()[0];
    if (aTrack && typeof aTrack.applyConstraints === "function") {
      try {
        await aTrack.applyConstraints({
          noiseSuppression,
          echoCancellation: true,
          autoGainControl: true,
        });
      } catch {}
    }
    syncControlButtons();
    toast(noiseSuppression ? "Noise suppression ON" : "Noise suppression OFF", "info");
  }

  async function toggleSpeakerOutput() {
    const vids = document.querySelectorAll("#call-remote-grid video");
    if (!navigator.mediaDevices?.enumerateDevices || !vids.length || typeof vids[0].setSinkId !== "function") {
      toast("Output device switching not supported by this browser.", "info");
      return;
    }
    try {
      const outs = (await navigator.mediaDevices.enumerateDevices()).filter((d) => d.kind === "audiooutput");
      if (!outs.length) return;
      speakerIndex = (speakerIndex + 1) % outs.length;
      for (const v of vids) await v.setSinkId(outs[speakerIndex].deviceId);
      toast(`Audio output: ${outs[speakerIndex].label || "Speaker"}`, "info");
    } catch {}
  }

  async function toggleNativePiP() {
    const remoteVid = document.querySelector("#call-remote-grid video");
    if (!remoteVid || typeof remoteVid.requestPictureInPicture !== "function") {
      minimized = !minimized;
      renderCallOverlay();
      return;
    }
    try {
      if (document.pictureInPictureElement) await document.exitPictureInPicture();
      else await remoteVid.requestPictureInPicture();
    } catch {
      minimized = !minimized;
      renderCallOverlay();
    }
  }

  async function handleWsEvent(msg) {
    const me = getCurrentUser();
    const myId = me ? Number(me.id) : -1;

    if (msg.type === "call:created") {
      if (activeCall) {
        activeCall.call_id = msg.call_id;
        activeCall.conv_type = msg.conv_type;
        activeCall.peer_cards = msg.peer_cards || {};
        activeCall.participants = msg.participants || [myId];
        activeCall.media_states = msg.media_states || {};
        renderCallOverlay();
      }
      return true;
    }

    if (msg.type === "call:invite") {
      if (Number(msg.initiator_id) === myId) return true;
      if (activeCall) {
        sendWs({ type: "call:reject", call_id: msg.call_id, reason: "busy" });
        return true;
      }
      pendingInvite = msg;
      const modal = document.getElementById("incoming-call-modal");
      const av = document.getElementById("inc-caller-avatar");
      const nameEl = document.getElementById("inc-caller-name");
      const subEl = document.getElementById("inc-call-sub");
      if (av && msg.caller) applyAvatarEl(av, msg.caller);
      if (nameEl) nameEl.textContent = msg.conv_type === "group" ? (msg.conv_title || "Group Call") : (msg.caller?.display_name || "Incoming Call");
      if (subEl) subEl.textContent = `Incoming ${msg.call_type === "video" ? "video" : "audio"} call...`;
      if (modal) modal.hidden = false;
      startRingtone("incoming");
      return true;
    }

    if (msg.type === "call:accepted") {
      if (!activeCall || Number(activeCall.call_id) !== Number(msg.call_id)) return true;
      stopRingtone();
      activeCall.status = "ongoing";
      activeCall.answered_at = msg.answered_at || activeCall.answered_at || Math.floor(Date.now() / 1000);
      activeCall.participants = msg.participants || activeCall.participants;
      activeCall.peer_cards = { ...(activeCall.peer_cards || {}), ...(msg.peer_cards || {}) };
      activeCall.media_states = { ...(activeCall.media_states || {}), ...(msg.media_states || {}) };
      if (!callTimerId) callTimerId = setInterval(updateCallStatusTimer, 1000);
      renderCallOverlay();

      // Initiator / existing peers create offers to newly accepted peer (deterministic tie-break: smaller uid initiates offer)
      for (const pUid of activeCall.participants) {
        if (Number(pUid) === myId || pcs.has(Number(pUid))) continue;
        const shouldOffer = myId < Number(pUid);
        await createPeerConnection(Number(pUid), shouldOffer);
      }
      return true;
    }

    if (msg.type === "call:rejected") {
      if (activeCall && Number(activeCall.call_id) === Number(msg.call_id)) {
        toast("A participant declined the call.", "info");
      }
      return true;
    }

    if (msg.type === "call:participant_left") {
      if (activeCall && Number(activeCall.call_id) === Number(msg.call_id)) {
        const leftUid = Number(msg.user_id);
        const pc = pcs.get(leftUid);
        if (pc) { try { pc.close(); } catch {} pcs.delete(leftUid); }
        remoteStreams.delete(leftUid);
        activeCall.participants = msg.participants || activeCall.participants.filter((x) => Number(x) !== leftUid);
        renderCallOverlay();
      }
      return true;
    }

    if (msg.type === "call:ended") {
      if (pendingInvite && Number(pendingInvite.call_id) === Number(msg.call_id)) {
        pendingInvite = null;
        stopRingtone();
        const inc = document.getElementById("incoming-call-modal");
        if (inc) inc.hidden = true;
      }
      if (activeCall && Number(activeCall.call_id) === Number(msg.call_id)) {
        const stLbl = msg.status === "declined" ? "Call declined" : (msg.status === "missed" ? "No answer" : "Call ended");
        toast(stLbl, "info");
        teardownCall(true);
      }
      if (onCallsUpdated) onCallsUpdated();
      return true;
    }

    if (msg.type === "call:media_state") {
      if (activeCall && Number(activeCall.call_id) === Number(msg.call_id)) {
        activeCall.media_states[String(msg.user_id)] = {
          audio_muted: Boolean(msg.audio_muted),
          video_enabled: Boolean(msg.video_enabled),
          screen_sharing: Boolean(msg.screen_sharing),
        };
        renderCallOverlay();
      }
      return true;
    }

    if (msg.type === "call:sdp") {
      if (!activeCall || Number(activeCall.call_id) !== Number(msg.call_id)) return true;
      const fromUid = Number(msg.from_user_id);
      const pc = await createPeerConnection(fromUid, false);
      try {
        await pc.setRemoteDescription(new RTCSessionDescription(msg.sdp));
        const q = iceCandidateQueues.get(fromUid) || [];
        while (q.length) {
          const cand = q.shift();
          try { await pc.addIceCandidate(new RTCIceCandidate(cand)); } catch {}
        }
        if (msg.sdp.type === "offer") {
          const answer = await pc.createAnswer();
          await pc.setLocalDescription(answer);
          sendWs({
            type: "call:sdp",
            call_id: activeCall.call_id,
            target_user_id: fromUid,
            sdp: { type: answer.type, sdp: answer.sdp },
          });
        }
      } catch {}
      return true;
    }

    if (msg.type === "call:ice") {
      if (!activeCall || Number(activeCall.call_id) !== Number(msg.call_id)) return true;
      const fromUid = Number(msg.from_user_id);
      const pc = pcs.get(fromUid);
      if (pc && pc.remoteDescription) {
        try { await pc.addIceCandidate(new RTCIceCandidate(msg.candidate)); } catch {}
      } else {
        const q = iceCandidateQueues.get(fromUid) || [];
        q.push(msg.candidate);
        iceCandidateQueues.set(fromUid, q);
      }
      return true;
    }

    return false;
  }

  // --- In-Chat Call Summary Card ---
  function renderCallCard(row, msg) {
    const meta = msg.metadata || {};
    const st = String(meta.status || "ended");
    const cType = meta.call_type === "video" ? "video" : "audio";
    const card = document.createElement("div");
    card.className = `call-log-card ${st}`;

    const icon = document.createElement("div");
    icon.className = "call-log-icon";
    icon.textContent = cType === "video" ? "📹" : "📞";

    const info = document.createElement("div");
    info.className = "call-log-info";
    const title = document.createElement("div");
    title.className = "call-log-title";
    title.textContent = msg.text || (st === "missed" ? `Missed ${cType} call` : `${cType === "video" ? "Video" : "Audio"} call`);
    const sub = document.createElement("div");
    sub.className = "call-log-sub";
    sub.textContent = st === "ended" && meta.duration_sec ? fmtCallTimer(meta.duration_sec) : st.charAt(0).toUpperCase() + st.slice(1);
    info.append(title, sub);

    const cbBtn = document.createElement("button");
    cbBtn.type = "button";
    cbBtn.className = "btn-mini";
    cbBtn.textContent = "Call back";
    cbBtn.onclick = () => startCall(msg.conversation_id, cType, msg.sender_display_label || "Call");

    card.append(icon, info, cbBtn);
    row.appendChild(card);
  }

  // --- Calls Navigation Tab ---
  async function renderCallsTab(wrap, query = "") {
    if (!wrap) return;
    wrap.replaceChildren();
    const q = String(query || "").trim().toLowerCase();

    const histCard = document.createElement("div");
    histCard.className = "sub-card";
    const ht = document.createElement("strong");
    ht.textContent = "Recent Calls";
    const histBody = document.createElement("div");
    histBody.className = "stack-xs";
    const ld = document.createElement("span");
    ld.className = "muted";
    ld.style.fontSize = "12px";
    ld.textContent = "Loading call history...";
    histBody.appendChild(ld);
    histCard.append(ht, histBody);
    wrap.appendChild(histCard);

    try {
      const r = await apiFetch("/v1/calls?limit=40");
      histBody.replaceChildren();
      const rows = r.ok ? await r.json() : [];
      const filteredRows = rows.filter((cl) => !q || String(cl.title || "").toLowerCase().includes(q));
      if (!filteredRows.length) {
        const empty = document.createElement("span");
        empty.className = "muted";
        empty.style.fontSize = "12px";
        empty.textContent = "No recent calls yet. Start an audio or video call below.";
        histBody.appendChild(empty);
      } else {
        for (const cl of filteredRows) {
          const rEl = document.createElement("div");
          rEl.className = `call-hist-row ${cl.status === "missed" || cl.status === "declined" ? "missed" : ""}`;
          const av = document.createElement("span");
          av.className = "avatar-circle sm";
          applyAvatarEl(av, cl.other_user || cl);
          const info = document.createElement("div");
          info.style.cssText = "flex:1;min-width:0;";
          const nm = document.createElement("strong");
          nm.style.cssText = "display:block;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;";
          nm.textContent = cl.title || "Call";
          const sub = document.createElement("div");
          sub.className = "muted";
          sub.style.fontSize = "11px";
          const arrow = cl.direction === "outgoing" ? "↗" : "↙";
          const durTxt = cl.status === "ended" && cl.duration_sec ? ` · ${fmtCallTimer(cl.duration_sec)}` : ` · ${cl.status}`;
          sub.textContent = `${arrow} ${cl.call_type === "video" ? "Video" : "Audio"}${durTxt}`;
          info.append(nm, sub);
          const acts = document.createElement("div");
          acts.style.cssText = "display:flex;gap:4px;";
          const aB = document.createElement("button");
          aB.type = "button"; aB.className = "btn-icon"; aB.textContent = "📞"; aB.title = "Audio call";
          aB.onclick = () => startCall(cl.conversation_id, "audio", cl.title);
          const vB = document.createElement("button");
          vB.type = "button"; vB.className = "btn-icon"; vB.textContent = "📹"; vB.title = "Video call";
          vB.onclick = () => startCall(cl.conversation_id, "video", cl.title);
          acts.append(aB, vB);
          rEl.append(av, info, acts);
          histBody.appendChild(rEl);
        }
      }
    } catch {
      histBody.replaceChildren();
      const err = document.createElement("span");
      err.className = "muted";
      err.style.fontSize = "12px";
      err.textContent = "Could not load call history.";
      histBody.appendChild(err);
    }

    // Quick start call contacts
    const cCard = document.createElement("div");
    cCard.className = "sub-card";
    const ctHdr = document.createElement("strong");
    ctHdr.textContent = "Start a Call";
    cCard.appendChild(ctHdr);
    const filtered = (getContacts() || []).filter((ct) => !q || `${ct.display_label} ${ct.username}`.toLowerCase().includes(q));
    if (!filtered.length) {
      const none = document.createElement("span");
      none.className = "muted";
      none.style.fontSize = "12px";
      none.textContent = "Add contacts to place quick audio or video calls.";
      cCard.appendChild(none);
    } else {
      for (const ct of filtered) {
        const row = document.createElement("div");
        row.className = "session-row";
        const left = document.createElement("div");
        left.style.cssText = "display:flex;align-items:center;gap:8px;min-width:0;";
        const av = document.createElement("span");
        av.className = "avatar-circle sm";
        applyAvatarEl(av, ct);
        const nm = document.createElement("span");
        nm.style.cssText = "white-space:nowrap;overflow:hidden;text-overflow:ellipsis;";
        nm.textContent = ct.display_label;
        left.append(av, nm);

        const acts = document.createElement("div");
        acts.style.cssText = "display:flex;gap:6px;";
        const launch = async (ctype) => {
          const r = await apiFetch("/v1/conversations", {
            method: "POST",
            body: JSON.stringify({ type: "direct", user_id: ct.user_id }),
          });
          if (r.ok) {
            const dm = await r.json();
            startCall(dm.id, ctype, ct.display_label);
          } else {
            toast("Cannot call this user.", "error");
          }
        };
        const aBtn = document.createElement("button");
        aBtn.type = "button"; aBtn.className = "btn-icon"; aBtn.textContent = "📞"; aBtn.title = "Audio call";
        aBtn.onclick = () => launch("audio");
        const vBtn = document.createElement("button");
        vBtn.type = "button"; vBtn.className = "btn-icon"; vBtn.textContent = "📹"; vBtn.title = "Video call";
        vBtn.onclick = () => launch("video");
        acts.append(aBtn, vBtn);
        row.append(left, acts);
        cCard.appendChild(row);
      }
    }
    wrap.appendChild(cCard);
  }

  function initUi() {
    document.getElementById("inc-accept-audio-btn")?.addEventListener("click", () => acceptIncomingCall("audio"));
    document.getElementById("inc-accept-video-btn")?.addEventListener("click", () => acceptIncomingCall("video"));
    document.getElementById("inc-decline-btn")?.addEventListener("click", declineIncomingCall);
    document.getElementById("call-ctrl-mic")?.addEventListener("click", toggleMute);
    document.getElementById("call-ctrl-video")?.addEventListener("click", toggleVideoSwitch);
    document.getElementById("call-ctrl-flip")?.addEventListener("click", flipCamera);
    document.getElementById("call-ctrl-screen")?.addEventListener("click", toggleScreenShare);
    document.getElementById("call-ctrl-blur")?.addEventListener("click", toggleBlur);
    document.getElementById("call-ctrl-ns")?.addEventListener("click", toggleNoiseSuppression);
    document.getElementById("call-ctrl-speaker")?.addEventListener("click", toggleSpeakerOutput);
    document.getElementById("call-ctrl-pip")?.addEventListener("click", toggleNativePiP);
    document.getElementById("call-ctrl-min")?.addEventListener("click", () => {
      minimized = !minimized;
      renderCallOverlay();
    });
    document.getElementById("call-ctrl-end")?.addEventListener("click", endActiveCall);

    // Draggable floating mini-call overlay
    const overlay = document.getElementById("call-overlay");
    if (overlay) {
      let drag = null;
      overlay.addEventListener("pointerdown", (e) => {
        if (!minimized || e.target.closest("button")) return;
        const rect = overlay.getBoundingClientRect();
        drag = { dx: e.clientX - rect.left, dy: e.clientY - rect.top };
        overlay.setPointerCapture?.(e.pointerId);
      });
      overlay.addEventListener("pointermove", (e) => {
        if (!drag || !minimized) return;
        overlay.style.left = `${Math.max(8, Math.min(window.innerWidth - 276, e.clientX - drag.dx))}px`;
        overlay.style.top = `${Math.max(8, Math.min(window.innerHeight - 186, e.clientY - drag.dy))}px`;
        overlay.style.right = "auto";
        overlay.style.bottom = "auto";
      });
      overlay.addEventListener("pointerup", () => { drag = null; });
    }

    window.addEventListener("beforeunload", () => {
      if (activeCall) endActiveCall();
    });
  }

  return {
    initUi,
    startCall,
    handleWsEvent,
    renderCallCard,
    renderCallsTab,
    endActiveCall,
    teardownCall,
  };
}
