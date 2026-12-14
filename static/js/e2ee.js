/**
 * End-to-End Encryption (E2EE) engine for NetChat Direct Messages (Phase B).
 *
 * Layer 2 crypto (on top of TLS/WSS Layer 1):
 * - Identity keys: ECDH P-256 (WebCrypto), stored non-extractable in IndexedDB.
 * - Key backup: PBKDF2-SHA-256 (600,000 iterations) + AES-256-GCM wrapping PKCS8 private key.
 * - DM Session: shared = ECDH(myPriv, peerPub) -> root = HKDF-SHA-256(shared, salt="minId:maxId", info="netchat-dm-v1")
 *   -> directional chainKey_0 = HKDF-SHA-256(root, salt="", info="chain:<senderId>")
 * - Per-message ratchet-lite: mk = HKDF(ck, "mk"), nextCk = HKDF(ck, "ck"), delete old ck & mk.
 * - AES-256-GCM with random 96-bit nonce and AAD = "<convId>:<senderId>:<n>:<clientMsgId>".
 * - Out-of-order support: up to 100 skipped message keys cached in IndexedDB.
 */

import { keystore } from "/static/js/keystore.js";

const utf8Enc = new TextEncoder();
const utf8Dec = new TextDecoder();

export const PBKDF2_ITERATIONS = 600000;
export const MAX_SKIPPED_KEYS = 100;

export function bytesToB64(bytes) {
  let bin = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    bin += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(bin);
}

export function b64ToBytes(b64) {
  const bin = atob(String(b64 || "").trim());
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

export function bytesToHex(bytes) {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

export function hasWebCrypto() {
  return Boolean(window.crypto && window.crypto.subtle);
}

export async function computeKeyId(spkiBytes) {
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", spkiBytes));
  return bytesToHex(digest).slice(0, 16);
}

/**
 * Safety Number: 12 groups of 5 digits derived deterministically from the two sorted SPKI keys.
 * Matches Python compute_safety_number() bit-for-bit.
 */
export async function computeSafetyNumber(pubKeyB64A, pubKeyB64B) {
  const a = b64ToBytes(pubKeyB64A);
  const b = b64ToBytes(pubKeyB64B);
  const cmp = (() => {
    const len = Math.min(a.length, b.length);
    for (let i = 0; i < len; i++) if (a[i] !== b[i]) return a[i] - b[i];
    return a.length - b.length;
  })();
  const first = cmp <= 0 ? a : b;
  const second = cmp <= 0 ? b : a;
  const combined = new Uint8Array(first.length + second.length);
  combined.set(first, 0);
  combined.set(second, first.length);

  const h0 = new Uint8Array(await crypto.subtle.digest("SHA-256", combined));
  const h1Input = new Uint8Array(h0.length + 1);
  h1Input.set(h0, 0);
  h1Input[h0.length] = 1;
  const h1 = new Uint8Array(await crypto.subtle.digest("SHA-256", h1Input));

  // Combine 64 bytes and take 12 chunks of 5 bytes -> 5-digit decimal groups
  const buf = new Uint8Array(64);
  buf.set(h0, 0);
  buf.set(h1, 32);
  const groups = [];
  for (let i = 0; i < 12; i++) {
    const off = i * 5;
    // Big-endian 40-bit unsigned integer mod 100000
    const val =
      ((buf[off] * 256 + buf[off + 1]) * 65536 +
        (buf[off + 2] * 256 + buf[off + 3])) *
        256 +
      buf[off + 4];
    groups.push(String(val % 100000).padStart(5, "0"));
  }
  return groups.join(" ");
}

export async function hkdfDeriveBytes(ikmBytes, saltBytes, infoStr, lengthBytes = 32) {
  const baseKey = await crypto.subtle.importKey("raw", ikmBytes, "HKDF", false, ["deriveBits"]);
  const bits = await crypto.subtle.deriveBits(
    {
      name: "HKDF",
      hash: "SHA-256",
      salt: saltBytes,
      info: utf8Enc.encode(infoStr),
    },
    baseKey,
    lengthBytes * 8
  );
  return new Uint8Array(bits);
}

export async function deriveRootAndChains(myPrivateKey, peerPubB64, userIdA, userIdB) {
  const peerPub = await crypto.subtle.importKey(
    "spki",
    b64ToBytes(peerPubB64),
    { name: "ECDH", namedCurve: "P-256" },
    false,
    []
  );
  const sharedBits = await crypto.subtle.deriveBits(
    { name: "ECDH", public: peerPub },
    myPrivateKey,
    256
  );
  const shared = new Uint8Array(sharedBits);
  const lo = Math.min(Number(userIdA), Number(userIdB));
  const hi = Math.max(Number(userIdA), Number(userIdB));
  const root = await hkdfDeriveBytes(shared, utf8Enc.encode(`${lo}:${hi}`), "netchat-dm-v1", 32);
  const chainA = await hkdfDeriveBytes(root, new Uint8Array(0), `chain:${userIdA}`, 32);
  const chainB = await hkdfDeriveBytes(root, new Uint8Array(0), `chain:${userIdB}`, 32);
  return { root, chainA, chainB };
}

export async function kdfChainStep(chainKeyBytes) {
  const messageKey = await hkdfDeriveBytes(chainKeyBytes, new Uint8Array(0), "mk", 32);
  const nextChainKey = await hkdfDeriveBytes(chainKeyBytes, new Uint8Array(0), "ck", 32);
  return { messageKey, nextChainKey };
}

export function buildAad(convId, senderId, n, clientMsgId) {
  return utf8Enc.encode(`${convId}:${senderId}:${n}:${clientMsgId}`);
}

export async function aesGcmEncrypt(keyBytes, plaintextStr, aadBytes, nonceBytes = null) {
  const nonce = nonceBytes || crypto.getRandomValues(new Uint8Array(12));
  const key = await crypto.subtle.importKey("raw", keyBytes, { name: "AES-GCM" }, false, ["encrypt"]);
  const ctBuf = await crypto.subtle.encrypt(
    { name: "AES-GCM", iv: nonce, additionalData: aadBytes },
    key,
    utf8Enc.encode(plaintextStr)
  );
  return { nonce, ct: new Uint8Array(ctBuf) };
}

export async function aesGcmDecrypt(keyBytes, nonceBytes, ctBytes, aadBytes) {
  const key = await crypto.subtle.importKey("raw", keyBytes, { name: "AES-GCM" }, false, ["decrypt"]);
  const ptBuf = await crypto.subtle.decrypt(
    { name: "AES-GCM", iv: nonceBytes, additionalData: aadBytes },
    key,
    ctBytes
  );
  return utf8Dec.decode(ptBuf);
}

// Password-based backup wrap/unwrap (PBKDF2-SHA-256 600,000 iterations + AES-256-GCM)
export async function wrapPrivateKeyBackup(pkcs8Bytes, password, iterations = PBKDF2_ITERATIONS) {
  const salt = crypto.getRandomValues(new Uint8Array(16));
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const pwKey = await crypto.subtle.importKey("raw", utf8Enc.encode(password), "PBKDF2", false, ["deriveKey"]);
  const aesKey = await crypto.subtle.deriveKey(
    { name: "PBKDF2", hash: "SHA-256", salt, iterations },
    pwKey,
    { name: "AES-GCM", length: 256 },
    false,
    ["encrypt"]
  );
  const ct = new Uint8Array(await crypto.subtle.encrypt({ name: "AES-GCM", iv }, aesKey, pkcs8Bytes));
  const combined = new Uint8Array(iv.length + ct.length);
  combined.set(iv, 0);
  combined.set(ct, iv.length);
  return {
    backup_blob: bytesToB64(combined),
    backup_salt: bytesToB64(salt),
    backup_iterations: iterations,
  };
}

export async function unwrapPrivateKeyBackup(backupBlobB64, saltB64, iterations, password) {
  const combined = b64ToBytes(backupBlobB64);
  const iv = combined.subarray(0, 12);
  const ct = combined.subarray(12);
  const salt = b64ToBytes(saltB64);
  const pwKey = await crypto.subtle.importKey("raw", utf8Enc.encode(password), "PBKDF2", false, ["deriveKey"]);
  const aesKey = await crypto.subtle.deriveKey(
    { name: "PBKDF2", hash: "SHA-256", salt, iterations: Number(iterations || PBKDF2_ITERATIONS) },
    pwKey,
    { name: "AES-GCM", length: 256 },
    false,
    ["decrypt"]
  );
  const pkcs8Buf = await crypto.subtle.decrypt({ name: "AES-GCM", iv }, aesKey, ct);
  return new Uint8Array(pkcs8Buf);
}

export function createE2eeController(ctx) {
  let myIdentity = null; // { userId, privateKey, publicKeyB64, keyId, createdAt }
  let idbUnavailable = false;
  const peerKeyBlocked = new Map(); // peerUserId -> { oldKeyId, newKey }

  async function generateAndUploadNewIdentity(userId, password = null) {
    // 1. Generate extractable pair ONLY briefly so we can wrap the backup
    const pair = await crypto.subtle.generateKey(
      { name: "ECDH", namedCurve: "P-256" },
      true,
      ["deriveBits"]
    );
    const spkiBytes = new Uint8Array(await crypto.subtle.exportKey("spki", pair.publicKey));
    const pkcs8Bytes = new Uint8Array(await crypto.subtle.exportKey("pkcs8", pair.privateKey));
    const publicKeyB64 = bytesToB64(spkiBytes);
    const keyId = await computeKeyId(spkiBytes);

    let backupFields = {};
    if (password) {
      backupFields = await wrapPrivateKeyBackup(pkcs8Bytes, password);
    }

    // 2. Immediately re-import private key as NON-extractable for IndexedDB
    const nonExtractablePriv = await crypto.subtle.importKey(
      "pkcs8",
      pkcs8Bytes,
      { name: "ECDH", namedCurve: "P-256" },
      false,
      ["deriveBits"]
    );
    // Zero temporary PKCS8 buffer
    pkcs8Bytes.fill(0);

    const resp = await ctx.apiFetch("/api/keys", {
      method: "PUT",
      body: JSON.stringify({
        public_key: publicKeyB64,
        device_id: "web",
        ...backupFields,
      }),
    });
    if (!resp.ok) throw new Error("Failed to upload public key");
    const rec = await resp.json();

    myIdentity = {
      userId,
      privateKey: nonExtractablePriv,
      publicKeyB64,
      keyId: rec.key_id || keyId,
      createdAt: rec.created_at || Math.floor(Date.now() / 1000),
    };
    try {
      await keystore.saveIdentity(myIdentity);
      await keystore.deleteAllSessionsForUser(userId);
    } catch {
      idbUnavailable = true;
      ctx.toast("IndexedDB is unavailable (private mode?). Keys live in memory only.", "warning");
    }
    return myIdentity;
  }

  async function restoreFromBackup(userId, backupData, password) {
    const pkcs8Bytes = await unwrapPrivateKeyBackup(
      backupData.backup_blob,
      backupData.backup_salt,
      backupData.backup_iterations,
      password
    );
    const nonExtractablePriv = await crypto.subtle.importKey(
      "pkcs8",
      pkcs8Bytes,
      { name: "ECDH", namedCurve: "P-256" },
      false,
      ["deriveBits"]
    );
    pkcs8Bytes.fill(0);
    myIdentity = {
      userId,
      privateKey: nonExtractablePriv,
      publicKeyB64: backupData.public_key,
      keyId: backupData.key_id,
      createdAt: backupData.created_at || Math.floor(Date.now() / 1000),
    };
    try {
      await keystore.saveIdentity(myIdentity);
    } catch {
      idbUnavailable = true;
    }
    return myIdentity;
  }

  async function initForUser(user, loginPassword = null) {
    if (!hasWebCrypto()) {
      ctx.toast("E2EE requires HTTPS or localhost (WebCrypto unavailable).", "warning");
      return null;
    }
    const uid = Number(user.id);
    try {
      const existing = await keystore.getIdentity(uid);
      if (existing && existing.privateKey && existing.publicKeyB64) {
        myIdentity = existing;
        // Ensure server has our public key (idempotent if unchanged)
        ctx.apiFetch("/api/keys", {
          method: "PUT",
          body: JSON.stringify({ public_key: existing.publicKeyB64, device_id: "web" }),
        }).catch(() => {});
        return myIdentity;
      }
    } catch {
      idbUnavailable = true;
      ctx.toast("IndexedDB blocked (private mode?). E2EE keys cannot be saved locally.", "error");
    }

    // No local identity: check if server has a backup to restore
    try {
      const bResp = await ctx.apiFetch("/api/keys/me/backup");
      if (bResp.ok) {
        const backup = await bResp.json();
        if (backup.has_backup && backup.backup_blob) {
          if (loginPassword) {
            try {
              return await restoreFromBackup(uid, backup, loginPassword);
            } catch {
              // Fall through to prompt if password didn't unwrap
            }
          }
          // Ask user via callback to unlock backup with password
          if (ctx.onNeedBackupUnlock) {
            ctx.onNeedBackupUnlock(backup);
            return null;
          }
        }
      }
    } catch {}

    // First-time setup: generate fresh identity + encrypted backup
    return generateAndUploadNewIdentity(uid, loginPassword);
  }

  async function getPeerKeyState(peerUserId, forceRefresh = false) {
    if (!myIdentity) return null;
    let cached = null;
    try {
      cached = await keystore.getPeer(myIdentity.userId, peerUserId);
    } catch {}

    if (cached && !forceRefresh && !peerKeyBlocked.has(peerUserId)) {
      return cached;
    }

    const resp = await ctx.apiFetch(`/api/keys/${peerUserId}`);
    if (!resp.ok) return null;
    const remote = await resp.json();

    if (cached && cached.keyId && cached.keyId !== remote.key_id) {
      // Peer's identity key changed! Block sending until user explicitly accepts
      peerKeyBlocked.set(peerUserId, {
        oldKeyId: cached.keyId,
        newKey: remote,
      });
      await keystore.savePeer(myIdentity.userId, peerUserId, {
        ...cached,
        verified: false,
        keyChangedWarning: true,
        pendingRemote: remote,
      }).catch(() => {});
      return { ...cached, keyChangedWarning: true, pendingRemote: remote };
    }

    const updated = {
      publicKeyB64: remote.public_key,
      keyId: remote.key_id,
      verified: cached ? Boolean(cached.verified) : false,
      keyChangedWarning: false,
    };
    await keystore.savePeer(myIdentity.userId, peerUserId, updated).catch(() => {});
    return updated;
  }

  async function acceptChangedPeerKey(convId, peerUserId) {
    if (!myIdentity) return false;
    const resp = await ctx.apiFetch(`/api/keys/${peerUserId}`);
    if (!resp.ok) return false;
    const remote = await resp.json();
    peerKeyBlocked.delete(peerUserId);
    await keystore.savePeer(myIdentity.userId, peerUserId, {
      publicKeyB64: remote.public_key,
      keyId: remote.key_id,
      verified: false,
      keyChangedWarning: false,
    }).catch(() => {});
    await keystore.deleteSessionsForConv(myIdentity.userId, convId).catch(() => {});
    return true;
  }

  async function getOrInitSession(convId, peerUserId, peerPubB64, peerKeyId) {
    let sess = null;
    try {
      sess = await keystore.getSession(myIdentity.userId, convId, peerKeyId);
    } catch {}
    if (sess && sess.sendChainB64 && sess.recvChainB64) return sess;

    const { chainA, chainB } = await deriveRootAndChains(
      myIdentity.privateKey,
      peerPubB64,
      myIdentity.userId,
      peerUserId
    );
    const fresh = {
      sendChainB64: bytesToB64(chainA),
      sendN: 0,
      recvChainB64: bytesToB64(chainB),
      recvN: 0,
      skipped: {}, // { [n]: mkB64 }
    };
    await keystore.saveSession(myIdentity.userId, convId, peerKeyId, fresh).catch(() => {});
    return fresh;
  }

  async function encryptDmMessage(convId, peerUserId, clientMsgId, text, replyPreview = null) {
    if (!myIdentity) throw new Error("Encryption identity not ready.");
    const peer = await getPeerKeyState(peerUserId, false);
    if (!peer || !peer.publicKeyB64) return null; // Peer has no key -> fallback allowed if server permits
    if (peer.keyChangedWarning || peerKeyBlocked.has(peerUserId)) {
      throw new Error("KEY_CHANGED");
    }

    const sess = await getOrInitSession(convId, peerUserId, peer.publicKeyB64, peer.keyId);
    const n = sess.sendN;
    const { messageKey, nextChainKey } = await kdfChainStep(b64ToBytes(sess.sendChainB64));
    const aad = buildAad(convId, myIdentity.userId, n, clientMsgId);
    const inner = JSON.stringify({ text, reply_preview: replyPreview || null });
    const { nonce, ct } = await aesGcmEncrypt(messageKey, inner, aad);

    // Advance ratchet and discard old chainKey & messageKey
    sess.sendChainB64 = bytesToB64(nextChainKey);
    sess.sendN = n + 1;
    messageKey.fill(0);
    await keystore.saveSession(myIdentity.userId, convId, peer.keyId, sess).catch(() => {});

    const envelope = {
      e2ee: "v1",
      n,
      nonce: bytesToB64(nonce),
      ct: bytesToB64(ct),
      sender_key_id: myIdentity.keyId,
    };
    // Cache our own plaintext locally by clientMsgId
    await keystore.savePlaintext(myIdentity.userId, clientMsgId, {
      convId,
      text,
      reply_preview: replyPreview || null,
      envelope,
    }).catch(() => {});
    return envelope;
  }

  async function decryptDmMessage(convId, peerUserId, msg) {
    if (!msg.e2ee || !msg.envelope) return msg;
    if (!myIdentity) {
      return { ...msg, text: "🔒 Message can't be decrypted on this device", _decryptFailed: true };
    }

    // 1. Check local decrypted cache first (by server id or client_msg_id)
    for (const key of [msg.id ? `m:${msg.id}` : null, msg.client_msg_id || null]) {
      if (!key) continue;
      try {
        const cached = await keystore.getPlaintext(myIdentity.userId, key);
        if (cached && (!msg.edited_at || cached.edited_at === msg.edited_at)) {
          return {
            ...msg,
            text: cached.text,
            reply_preview: cached.reply_preview || msg.reply_preview,
          };
        }
      } catch {}
    }

    // Own message from another device without local cache cannot be decrypted (send chain advanced)
    if (Number(msg.sender_id) === Number(myIdentity.userId)) {
      return {
        ...msg,
        text: "🔒 Message can't be decrypted on this device (sent from another session)",
        _decryptFailed: true,
      };
    }

    const env = msg.envelope;
    const peer = await getPeerKeyState(peerUserId, false);
    if (!peer || !peer.publicKeyB64) {
      return { ...msg, text: "🔒 Message can't be decrypted on this device", _decryptFailed: true };
    }

    try {
      const peerKeyId = env.sender_key_id || peer.keyId;
      const sess = await getOrInitSession(convId, peerUserId, peer.publicKeyB64, peerKeyId);
      const n = Number(env.n);
      let mkBytes = null;

      if (n < sess.recvN) {
        const storedB64 = sess.skipped && sess.skipped[String(n)];
        if (!storedB64) throw new Error("Skipped key already consumed or unavailable");
        mkBytes = b64ToBytes(storedB64);
        delete sess.skipped[String(n)];
      } else {
        if (n - sess.recvN > MAX_SKIPPED_KEYS) {
          throw new Error("Too many skipped messages (>100); reset session required");
        }
        let ck = b64ToBytes(sess.recvChainB64);
        let idx = sess.recvN;
        sess.skipped = sess.skipped || {};
        while (idx < n) {
          const step = await kdfChainStep(ck);
          sess.skipped[String(idx)] = bytesToB64(step.messageKey);
          ck = step.nextChainKey;
          idx += 1;
        }
        const curStep = await kdfChainStep(ck);
        mkBytes = curStep.messageKey;
        sess.recvChainB64 = bytesToB64(curStep.nextChainKey);
        sess.recvN = n + 1;
      }

      const aad = buildAad(convId, msg.sender_id, n, msg.client_msg_id);
      const plainJson = await aesGcmDecrypt(mkBytes, b64ToBytes(env.nonce), b64ToBytes(env.ct), aad);
      mkBytes.fill(0);
      await keystore.saveSession(myIdentity.userId, convId, peerKeyId, sess).catch(() => {});

      const parsed = JSON.parse(plainJson);
      const plainText = String(parsed.text || "");
      const replyPrev = parsed.reply_preview || null;
      const cacheData = { convId, text: plainText, reply_preview: replyPrev, edited_at: msg.edited_at || null };
      if (msg.id) await keystore.savePlaintext(myIdentity.userId, `m:${msg.id}`, cacheData).catch(() => {});
      if (msg.client_msg_id) await keystore.savePlaintext(myIdentity.userId, msg.client_msg_id, cacheData).catch(() => {});

      return { ...msg, text: plainText, reply_preview: replyPrev };
    } catch (err) {
      console.warn("[E2EE] Decryption failed for msg", msg.id, err?.message || err);
      return {
        ...msg,
        text: "🔒 Message can't be decrypted on this device",
        _decryptFailed: true,
      };
    }
  }

  async function cacheOwnMessageId(clientMsgId, msgId, convId, text, replyPreview = null, editedAt = null) {
    if (!myIdentity || !msgId) return;
    await keystore.savePlaintext(myIdentity.userId, `m:${msgId}`, {
      convId,
      text,
      reply_preview: replyPreview,
      edited_at: editedAt,
    }).catch(() => {});
  }

  async function getSafetyNumberForPeer(peerUserId) {
    if (!myIdentity) return null;
    const peer = await getPeerKeyState(peerUserId, false);
    if (!peer || !peer.publicKeyB64) return null;
    const safetyNumber = await computeSafetyNumber(myIdentity.publicKeyB64, peer.publicKeyB64);
    return {
      safetyNumber,
      verified: Boolean(peer.verified),
      keyChangedWarning: Boolean(peer.keyChangedWarning || peerKeyBlocked.has(peerUserId)),
      peerKeyId: peer.keyId,
    };
  }

  async function setPeerVerified(peerUserId, verified) {
    if (!myIdentity) return;
    const peer = await getPeerKeyState(peerUserId, false);
    if (!peer) return;
    await keystore.savePeer(myIdentity.userId, peerUserId, {
      ...peer,
      verified: Boolean(verified),
    }).catch(() => {});
  }

  async function handleKeyChangedEvent(ev) {
    if (!myIdentity) return;
    const peerId = Number(ev.user_id);
    if (peerId === Number(myIdentity.userId)) return;
    await getPeerKeyState(peerId, true);
  }

  async function searchLocalCache(query) {
    if (!myIdentity) return [];
    const q = String(query || "").trim().toLowerCase();
    if (!q) return [];
    try {
      const all = await keystore.getAllPlaintextsForUser(myIdentity.userId);
      return all.filter((r) => String(r.text || "").toLowerCase().includes(q));
    } catch {
      return [];
    }
  }

  return {
    initForUser,
    generateAndUploadNewIdentity,
    restoreFromBackup,
    getIdentity: () => myIdentity,
    isIdbUnavailable: () => idbUnavailable,
    getPeerKeyState,
    acceptChangedPeerKey,
    encryptDmMessage,
    decryptDmMessage,
    cacheOwnMessageId,
    getSafetyNumberForPeer,
    setPeerVerified,
    handleKeyChangedEvent,
    searchLocalCache,
    isPeerBlocked: (uid) => peerKeyBlocked.has(Number(uid)),
  };
}
