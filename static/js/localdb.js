/**
 * Local IndexedDB cache & offline outbox queue for NetChat Messenger.
 * Stores per-user conversations, message histories, and unsent outbox messages,
 * with a clean in-memory Map fallback when IndexedDB is restricted.
 */

const DB_NAME = "netchat_messenger_cache_v1";
const DB_VERSION = 1;

let dbPromise = null;
const memFallback = {
  conversations: new Map(),
  messages: new Map(),
  outbox: new Map(),
};
let useMemoryOnly = false;

function openCacheDb() {
  if (useMemoryOnly) return Promise.reject(new Error("Using memory fallback"));
  if (dbPromise) return dbPromise;
  dbPromise = new Promise((resolve, reject) => {
    if (typeof indexedDB === "undefined") {
      useMemoryOnly = true;
      reject(new Error("IndexedDB unavailable"));
      return;
    }
    try {
      const req = indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains("conversations")) {
          const cs = db.createObjectStore("conversations", { keyPath: "cache_key" });
          cs.createIndex("by_user", "user_id", { unique: false });
        }
        if (!db.objectStoreNames.contains("messages")) {
          const ms = db.createObjectStore("messages", { keyPath: "cache_key" });
          ms.createIndex("by_user", "user_id", { unique: false });
          ms.createIndex("by_user_conv", ["user_id", "conversation_id"], { unique: false });
        }
        if (!db.objectStoreNames.contains("outbox")) {
          const ob = db.createObjectStore("outbox", { keyPath: "cache_key" });
          ob.createIndex("by_user", "user_id", { unique: false });
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => {
        useMemoryOnly = true;
        reject(req.error || new Error("IndexedDB open failed"));
      };
    } catch (err) {
      useMemoryOnly = true;
      reject(err);
    }
  });
  return dbPromise;
}

function msgCacheKey(userId, msg) {
  const uid = Number(userId);
  const stable = msg.client_msg_id ? `cm:${msg.client_msg_id}` : `id:${msg.id}`;
  return `${uid}:${stable}`;
}

async function idbGetAllByIndex(storeName, indexName, query) {
  try {
    const db = await openCacheDb();
    return await new Promise((resolve, reject) => {
      const tx = db.transaction(storeName, "readonly");
      const req = tx.objectStore(storeName).index(indexName).getAll(query);
      req.onsuccess = () => resolve(req.result || []);
      req.onerror = () => reject(req.error);
    });
  } catch {
    const uid = Array.isArray(query) ? Number(query[0]) : Number(query);
    const cid = Array.isArray(query) ? Number(query[1]) : null;
    const all = Array.from(memFallback[storeName].values());
    return all.filter((r) => Number(r.user_id) === uid && (cid === null || Number(r.conversation_id) === cid));
  }
}

async function idbPutMany(storeName, records) {
  if (!records || !records.length) return;
  try {
    const db = await openCacheDb();
    await new Promise((resolve, reject) => {
      const tx = db.transaction(storeName, "readwrite");
      const store = tx.objectStore(storeName);
      for (const rec of records) store.put(rec);
      tx.oncomplete = () => resolve(true);
      tx.onerror = () => reject(tx.error);
    });
  } catch {
    for (const rec of records) memFallback[storeName].set(rec.cache_key, rec);
  }
}

async function idbDeleteKeys(storeName, keys) {
  if (!keys || !keys.length) return;
  try {
    const db = await openCacheDb();
    await new Promise((resolve, reject) => {
      const tx = db.transaction(storeName, "readwrite");
      const store = tx.objectStore(storeName);
      for (const k of keys) store.delete(k);
      tx.oncomplete = () => resolve(true);
      tx.onerror = () => reject(tx.error);
    });
  } catch {
    for (const k of keys) memFallback[storeName].delete(k);
  }
}

export const localdb = {
  async init() {
    try {
      await openCacheDb();
    } catch {}
  },

  async getConversations(userId) {
    if (!userId) return [];
    const uid = Number(userId);
    const rows = await idbGetAllByIndex("conversations", "by_user", uid);
    return rows
      .sort((a, b) => {
        if (Boolean(b.pinned) !== Boolean(a.pinned)) return b.pinned ? 1 : -1;
        const bLm = Number(b.last_message?.id || 0);
        const aLm = Number(a.last_message?.id || 0);
        if (bLm !== aLm) return bLm - aLm;
        return Number(b.id) - Number(a.id);
      })
      .map(({ cache_key, user_id, ...rest }) => rest);
  },

  async saveConversations(userId, list) {
    if (!userId || !Array.isArray(list)) return;
    const uid = Number(userId);
    const recs = list.map((c) => ({
      ...c,
      user_id: uid,
      cache_key: `${uid}:${c.id}`,
    }));
    await idbPutMany("conversations", recs);
  },

  async getMessages(userId, convId, limit = 80) {
    if (!userId || !convId) return [];
    const rows = await idbGetAllByIndex("messages", "by_user_conv", [Number(userId), Number(convId)]);
    const cleaned = rows
      .map(({ cache_key, user_id, ...rest }) => rest)
      .sort((a, b) => {
        const at = Number(a.ts || 0);
        const bt = Number(b.ts || 0);
        if (at !== bt) return at - bt;
        return Number(a.id || 0) - Number(b.id || 0);
      });
    return limit > 0 ? cleaned.slice(-limit) : cleaned;
  },

  async putMessage(userId, msg) {
    if (!userId || !msg || !msg.conversation_id) return;
    const uid = Number(userId);
    const rec = {
      ...msg,
      user_id: uid,
      conversation_id: Number(msg.conversation_id),
      cache_key: msgCacheKey(uid, msg),
    };
    await idbPutMany("messages", [rec]);
  },

  async putMessages(userId, convId, list) {
    if (!userId || !convId || !Array.isArray(list) || !list.length) return;
    const uid = Number(userId);
    const cid = Number(convId);
    const recs = list.map((m) => ({
      ...m,
      user_id: uid,
      conversation_id: cid,
      cache_key: msgCacheKey(uid, m),
    }));
    await idbPutMany("messages", recs);
  },

  async deleteMessage(userId, msg) {
    if (!userId || !msg) return;
    const uid = Number(userId);
    const keys = [];
    if (msg.client_msg_id) keys.push(`${uid}:cm:${msg.client_msg_id}`);
    if (msg.id) keys.push(`${uid}:id:${msg.id}`);
    await idbDeleteKeys("messages", keys);
  },

  async getOutbox(userId) {
    if (!userId) return [];
    const rows = await idbGetAllByIndex("outbox", "by_user", Number(userId));
    return rows
      .sort((a, b) => Number(a.created_at || 0) - Number(b.created_at || 0))
      .map(({ cache_key, user_id, ...rest }) => rest);
  },

  async putOutbox(userId, entry) {
    if (!userId || !entry || !entry.client_msg_id) return;
    const uid = Number(userId);
    await idbPutMany("outbox", [
      {
        ...entry,
        user_id: uid,
        cache_key: `${uid}:${entry.client_msg_id}`,
        created_at: entry.created_at || Date.now(),
      },
    ]);
  },

  async deleteOutbox(userId, clientMsgId) {
    if (!userId || !clientMsgId) return;
    await idbDeleteKeys("outbox", [`${Number(userId)}:${clientMsgId}`]);
  },
};
