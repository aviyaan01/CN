/**
 * IndexedDB KeyStore for NetChat E2EE (Phase B).
 * Stores non-extractable ECDH identity keys, peer public key cache + verification state,
 * per-DM ratchet chain states & skipped message keys, and local decrypted plaintext cache.
 * Never stores keys in localStorage.
 */

const DB_NAME = "netchat_e2ee_v1";
const DB_VERSION = 1;

let dbPromise = null;

function openDb() {
  if (dbPromise) return dbPromise;
  dbPromise = new Promise((resolve, reject) => {
    if (typeof indexedDB === "undefined") {
      reject(new Error("IndexedDB is not available in this browser (e.g. private mode)."));
      return;
    }
    try {
      const req = indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains("identities")) {
          db.createObjectStore("identities", { keyPath: "userId" });
        }
        if (!db.objectStoreNames.contains("peers")) {
          db.createObjectStore("peers", { keyPath: "id" }); // `${myUserId}:${peerUserId}`
        }
        if (!db.objectStoreNames.contains("sessions")) {
          db.createObjectStore("sessions", { keyPath: "id" }); // `${myUserId}:${convId}:${peerKeyId}`
        }
        if (!db.objectStoreNames.contains("plaintext")) {
          db.createObjectStore("plaintext", { keyPath: "id" }); // `${myUserId}:${msgIdOrCmid}`
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error || new Error("IndexedDB blocked or unavailable."));
    } catch (err) {
      reject(err);
    }
  });
  return dbPromise;
}

async function idbGet(storeName, key) {
  const db = await openDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(storeName, "readonly");
    const req = tx.objectStore(storeName).get(key);
    req.onsuccess = () => resolve(req.result || null);
    req.onerror = () => reject(req.error);
  });
}

async function idbPut(storeName, value) {
  const db = await openDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(storeName, "readwrite");
    const req = tx.objectStore(storeName).put(value);
    req.onsuccess = () => resolve(true);
    req.onerror = () => reject(req.error);
  });
}

async function idbDelete(storeName, key) {
  const db = await openDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(storeName, "readwrite");
    const req = tx.objectStore(storeName).delete(key);
    req.onsuccess = () => resolve(true);
    req.onerror = () => reject(req.error);
  });
}

async function idbGetAll(storeName) {
  const db = await openDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(storeName, "readonly");
    const req = tx.objectStore(storeName).getAll();
    req.onsuccess = () => resolve(req.result || []);
    req.onerror = () => reject(req.error);
  });
}

export const keystore = {
  async getIdentity(userId) {
    return idbGet("identities", Number(userId));
  },
  async saveIdentity(record) {
    // record: { userId, privateKey (non-extractable CryptoKey), publicKeyB64, keyId, createdAt }
    return idbPut("identities", { ...record, userId: Number(record.userId) });
  },
  async deleteIdentity(userId) {
    return idbDelete("identities", Number(userId));
  },

  async getPeer(myUserId, peerUserId) {
    return idbGet("peers", `${myUserId}:${peerUserId}`);
  },
  async savePeer(myUserId, peerUserId, data) {
    return idbPut("peers", { id: `${myUserId}:${peerUserId}`, myUserId, peerUserId, ...data });
  },

  async getSession(myUserId, convId, peerKeyId) {
    return idbGet("sessions", `${myUserId}:${convId}:${peerKeyId}`);
  },
  async saveSession(myUserId, convId, peerKeyId, state) {
    return idbPut("sessions", {
      id: `${myUserId}:${convId}:${peerKeyId}`,
      myUserId,
      convId,
      peerKeyId,
      ...state,
    });
  },
  async deleteSessionsForConv(myUserId, convId) {
    const all = await idbGetAll("sessions");
    for (const s of all) {
      if (s.myUserId === myUserId && s.convId === convId) {
        await idbDelete("sessions", s.id);
      }
    }
  },
  async deleteAllSessionsForUser(myUserId) {
    const all = await idbGetAll("sessions");
    for (const s of all) {
      if (s.myUserId === myUserId) await idbDelete("sessions", s.id);
    }
  },

  async getPlaintext(myUserId, msgKey) {
    const row = await idbGet("plaintext", `${myUserId}:${msgKey}`);
    return row || null;
  },
  async savePlaintext(myUserId, msgKey, data) {
    return idbPut("plaintext", { id: `${myUserId}:${msgKey}`, myUserId, ...data });
  },
  async getAllPlaintextsForUser(myUserId) {
    const all = await idbGetAll("plaintext");
    return all.filter((r) => r.myUserId === myUserId);
  },
};
