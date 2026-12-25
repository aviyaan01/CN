# NetChat → Messenger Upgrade Plan & Architecture Contract

**Status:** Audit & Architecture Contract (No application code modified in this step)  
**Baseline Test Run:** `59 passed in 49.15s` across 17 `tests/test_*.py` files (19 Python files in `tests/`, SQLite isolated test harness)  
**Blueprint Source Note:** `messenger_blueprint.md` was **not present** in the repository at audit time. Every item in the matrix below is mapped against the actual codebase and the Sections 1–6 blueprint requirements & event contracts provided in the upgrade prompt. Unspecified micro-details (e.g., exact custom hex tokens, story/vanish default durations, STUN/TURN provider choice) are explicitly flagged in **Section 7 (Open Blueprint Confirmations)** rather than guessed.

---

## 1. Repository Architecture Snapshot

| Layer | Key Files Inspected | Notes |
|---|---|---|
| **Web / WS Entrypoint** | `app/main.py` (2,594 lines) | FastAPI app, REST APIs, `/ws` chat WebSocket, `/ws/admin`, `/ws/stats`, `/ws/events`, `/ws/lab`, `/ws/nettools`, static HTML pages (`/`, `/lifecycle`, `/dashboard`, `/architecture`, `/network-lab`, `/admin`), `/health` |
| **Shared Chat Hub** | `app/hub.py` (2,030 lines) | Thread-safe `ChatHub` (`threading.Lock`) shared between FastAPI WebSockets (`WebClient` + `asyncio.Queue`) and raw TCP (`TcpClient`), heartbeat loop, E2EE envelope validation, word filter, rate limiting |
| **Database Layer** | `app/db.py` (4,149 lines) | Triple-backend (`Turso/libsql_client` -> `PostgreSQL/psycopg_pool` -> `SQLite/sqlite3`), unified `_init_schema()`, 23 tables |
| **File Transfer & Storage** | `app/filetransfer.py` (762 lines) | Chunked WS upload (`CRC32` per chunk, `SHA-256` whole file, magic-byte MIME sniffing, `TokenBucket` 2 MB/s flow control), Supabase Storage (`supabase://` + signed 307 redirects) with local `uploads/` fallback |
| **Crypto & Keys** | `app/crypto.py` (170 lines) | Transport RSA-2048 OAEP + AES-256-GCM; server private key stored in `SERVER_RSA_PRIVATE_KEY` env, `server_secrets` DB table, or `keys/server_private.pem` fallback |
| **Wire Protocol** | `app/protocol.py` (126 lines) | JSON line protocol (`\n`-delimited, 64 KB max line, `LineBuffer`, `crc32_of`, strict `KNOWN_TYPES` whitelist of 36 types) |
| **Config & Limits** | `app/config.py`, `app/ratelimit.py`, `app/events.py`, `app/netstats.py` | `.env` + env loader, `TokenBucket`, ring buffers (500 socket events, 300 app logs), connection stats |
| **Raw TCP & Labs** | `app/tcp_server.py`, `app/backlog_lab.py`, `app/nettools.py`, `clients/tcp_client.py` | Raw `AF_INET`/`SOCK_STREAM` server (`:55555`), isolated backlog lab, whitelisted ping/traceroute, Python CLI client with DM E2EE |
| **Primary Frontend UI** | `static/index.html`, `static/js/shell.js` (2,968 lines), `static/js/attachments.js` (1,401 lines), `static/js/e2ee.js` (616 lines), `static/js/keystore.js` (143 lines), `static/js/ui.js` (406 lines) | Vanilla ESM modules, 3-pane `.wa-shell`, WebCrypto P-256 E2EE + IndexedDB (`netchat_e2ee_v1`), QR invite/verify (`qrcode.min.js`, `jsQR.min.js`). Note: `static/app.js` is legacy and not loaded by `static/index.html`. |
| **CSS & Design Tokens** | `static/css/theme.css`, `base.css`, `components.css`, `shell.css`, `attachments.css`, `e2ee.css`, `chat.css` | CSS variables for dark/light themes, Inter + Hind Siliguri (Bangla) + JetBrains Mono, 44px touch targets, presenter mode |
| **Admin / Lab UIs** | `static/admin.html` + `js/admin.js`, `dashboard.html` + `dashboard.js`, `lifecycle.html` + `lifecycle.js`, `network-lab.html` + `network-lab.js`, `architecture.html` | Separate pages & WS streams (`admin.js` / `dashboard.js` / `lifecycle.js` / `network-lab.js`) |
| **Deployment** | `render.yaml`, `Dockerfile`, `Procfile`, `requirements.txt` | Single-worker `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1`, `healthCheckPath: /health` |

---

## 2. Current vs. Blueprint Feature Gap Matrix (Sections 1–6)

### Section 1: Core Messaging

| Blueprint Capability | Status | Current Implementation & Exact References | Gap / Target Work |
|---|---|---|---|
| 1-to-1 Direct Messages | **Already Exists** | `POST /api/conversations/dm` (`app/main.py:798`), `get_or_create_dm()` (`app/db.py`), `conversations.type = 'dm'` & `dm_key` (`app/db.py:276-282`) | None for baseline; extend for vanish mode & calls |
| Group Conversations | **Already Exists** | `POST /api/groups`, `/api/groups/{id}/*`, `/api/group-invites/{code}/*` (`app/main.py:979-1145`), `create_group_conversation()` (`app/db.py:3555`), 3-step wizard (`static/index.html:470-507`) | Add mentions `@user` & pinned messages if desired |
| Idempotent Delivery (`client_msg_id`) & Outbox Queue | **Already Exists** | `UNIQUE (sender_id, client_msg_id)` in `messages` (`app/db.py:326`), `save_conv_message()` (`app/db.py:2506`), client `outbox` + `flushOutbox()` (`static/js/shell.js:35,1106`) | Add blueprint WS event aliases if migrating wire names |
| Single / Double / Read Ticks (`sent` / `delivered` / `read`) | **Already Exists** | `message_receipts` table (`app/db.py:332-340`), `deliver_offline_messages()` (`app/hub.py:1430`), `notify_read_receipts()` (`app/hub.py:1469`), `POST /api/conversations/{id}/read` (`app/main.py:848`) | Coexist with `message:delivered` / `message:read` |
| Reply / Quote Messages | **Already Exists** | `messages.reply_to_id` (`app/db.py:321`), `reply-bar` & `.reply-quote-box` (`static/index.html:220-226`, `static/js/shell.js:689-707`) | None |
| Edit Messages (within configurable window + history) | **Already Exists** | `message_edits` table (`app/db.py:517-524`), `edit_window_minutes` setting (`app/db.py:1383`), `_handle_msg_edit()` (`app/hub.py:1825`) | None |
| Delete for Me / Delete for Everyone | **Already Exists** | `message_hidden` table (`app/db.py:508-514`), `delete_for_everyone_window_minutes` (`app/db.py:1384`), `_handle_msg_delete()` (`app/hub.py:1947`) | None |
| Emoji Reactions | **Already Exists** | `reactions` table (`app/db.py:527-535`), `_handle_msg_react()` (`app/hub.py:1994`), `ALLOWED_REACTIONS` (`static/js/shell.js:42`) | Expand reaction picker if blueprint requires full emoji reactions |
| Typing Indicators (throttled) | **Already Exists** | `_handle_typing()` (`app/hub.py:1798`, 2s throttle), `typingState` (`static/js/shell.js:1186-1198`) | Support `typing:start` / `typing:stop` aliases + per-user group typing names |
| Online Presence & Last Seen | **Already Exists** | `_broadcast_presence()` (`app/hub.py:1335`), `can_see_presence()` (`app/db.py:2725`), `users.last_seen_at` (`app/db.py:478`) | Coexist with `presence:update` |
| Pin / Mute / Archive / Unread Divider / In-Chat Search | **Already Exists** | `conversation_members.{pinned,archived,muted_until,last_read_message_id}` (`app/db.py:293-303`), `PATCH /api/conversations/{id}/me` (`app/main.py:863`), `#conv-search-bar` (`static/index.html:206-213`), `.unread-divider` (`static/js/shell.js:612-618`) | None |
| Message Forwarding, Pinned Messages in Chat, `@` Mentions, Link Preview Cards | **Missing** | `messages` has no `forwarded_from_id` or `pinned_at`; no server link-unfurl endpoint; no `@mention` parser | Add optional columns/UI if included in blueprint |

### Section 2: Rich Media

| Blueprint Capability | Status | Current Implementation & Exact References | Gap / Target Work |
|---|---|---|---|
| Chunked Upload, CRC32, SHA-256, Flow Control | **Already Exists** | `FileTransferManager` (`app/filetransfer.py:310-762`), `file_start`/`file_chunk`/`file_ack`/`file_end` (`app/hub.py:698-755`) | None |
| Cloud Persistence (Supabase Storage) + Local Fallback | **Already Exists** | `_upload_to_supabase()`, `create_cloud_signed_url()`, `delete_stored_file()` (`app/filetransfer.py:228-293,690-715`), `307` signed redirect (`app/main.py:1472-1565`) | None |
| Magic-Byte MIME Sniffing & SVG/HTML XSS Blocking | **Already Exists** | `detect_mime()` & `INLINE_SAFE_MIMES` (`app/filetransfer.py:34-190`) | None |
| Photo/Video/Doc/Camera Picker, Drag-Drop, Paste, Multi-file (up to 10) | **Already Exists** | `static/js/attachments.js:12,1200-1315`, `static/index.html:233-253` | None |
| Client Thumbnails & Media Lightbox + Media/Files/Links Drawer | **Already Exists** | `generateImageThumb()` (`static/js/attachments.js:90-120`), `openLightbox()` & `renderMediaDrawerSection()` (`static/js/attachments.js:870-1240`) | None |
| Voice Recording & Waveform Player | **Already Exists** | `#voice-rec-bar` (`static/index.html:239-245`), `startVoiceRecording()` (`static/js/attachments.js:243`) & `renderVoicePlayer()` (`static/js/attachments.js:340`) | Check if blueprint requires speed toggle (`1x/1.5x/2x`) or waveform seeking |
| Client-Side Image Resize/Compression, Stickers/GIFs | **Missing** | `generateImageThumb()` only builds a 320px JPEG preview; raw file bytes are uploaded unmodified; no sticker/GIF tables or endpoints | Add optional canvas image compression & sticker/GIF pack picker if required |

### Section 3: Voice & Video Calling

| Blueprint Capability | Status | Current Implementation & Exact References | Gap / Target Work |
|---|---|---|---|
| 1:1 Audio / Video Calls (WebRTC) | **Missing** | `navigator.mediaDevices.getUserMedia` is only used for QR camera scanning (`static/js/shell.js:1585`) and voice notes (`attachments.js`). No WebRTC `RTCPeerConnection` or call UI exists. | Add WebRTC client controller (`static/js/calls.js`), call modal/floating bar, mute/camera/speaker/screen-share controls |
| Call Signaling over WebSocket (`call:*`) | **Missing** | No `call:*` message types in `app/protocol.py:12-54` or `app/hub.py:464-758` | Add `call:invite` / `call:ringing` / `call:accept` / `call:reject` / `call:offer` / `call:answer` / `call:ice` / `call:end` (or exact blueprint names) |
| Call History Persistence & Missed Call Messages | **Missing** | No `calls` table in `app/db.py`; no `kind='call'` system cards | Add `calls` (+ `call_participants`) table, `GET /api/calls`, and in-chat call log bubbles |
| ICE / STUN / TURN Server Configuration | **Missing** | No `TURN_*` / `STUN_*` vars in `app/config.py` | Add `ICE_SERVERS_JSON` or `TURN_URL`/`TURN_USERNAME`/`TURN_CREDENTIAL` in `app/config.py` + `GET /api/calls/ice-servers` |

### Section 4: Stories / Notes / Vanish Mode

| Blueprint Capability | Status | Current Implementation & Exact References | Gap / Target Work |
|---|---|---|---|
| 24h Ephemeral Stories (Text / Image / Video + Viewers + Replies) | **Missing** | No `stories` or `story_views` tables in `app/db.py`; no story tray in `static/index.html` | Add `stories` & `story_views` tables, REST CRUD + expiry cleanup, story tray + fullscreen viewer UI |
| 24h Notes (Short Status Bubbles above Chat List) | **Missing** | Only static `users.about` (`app/db.py:474`) exists | Add `user_notes` (or `notes`) table with `expires_at`, `POST/DELETE /api/notes`, horizontal notes strip in list pane |
| Vanish Mode / Disappearing Messages | **Missing** | `messages` table (`app/db.py:314-328`) has no `expires_at` or `vanish` column; `conversations` has no `vanish_ttl` / `vanish_mode` | Add `conversations.vanish_mode` / `vanish_ttl` and `messages.expires_at`, toggle endpoint + system banner, periodic/lazy expiry purge |

### Section 5: Channels / Communities

| Blueprint Capability | Status | Current Implementation & Exact References | Gap / Target Work |
|---|---|---|---|
| Broadcast-Only Groups (`announce_only`) | **Partially Exists** | `conversations.announce_only` & `admins_edit_only` (`app/db.py:609-610`), enforced in `_handle_msg_send()` (`app/hub.py:1707`) & `FileTransferManager.start()` (`app/filetransfer.py:378`) | Extend to full public/discoverable `type='channel'` with follower/subscriber model |
| Public Channels (Directory, Subscribe/Unsubscribe, View Counts) | **Missing** | `conversations.type` only handles `'dm'` and `'group'` (`app/db.py:276,3672`); `get_group_details` blocks non-members (`app/db.py:3622`) | Add `type='channel'`, `is_public`, `handle`/slug, channel discovery endpoint, subscribe/unsubscribe, view count tracking |
| Communities (Parent Container Grouping Multiple Channels/Chats) | **Missing** | No `communities` or `parent_id` hierarchy in `conversations` (`app/db.py:274-288`) | Add `communities` / `community_members` (or `conversations.community_id`), community creation/join & grouped sidebar |
| Legacy Named Rooms (`rooms_meta`) | **Already Exists** | `rooms_meta` (`app/db.py:438-455`), `join` / `leave` / `chat` (`app/hub.py:514-695`), `/api/admin/rooms` (`app/main.py:1876-1956`) | Preserve untouched for `tcp_client.py` & Admin Panel compatibility |

### Section 6: Privacy, E2EE & Multi-Device

| Blueprint Capability | Status | Current Implementation & Exact References | Gap / Target Work |
|---|---|---|---|
| DM E2EE (ECDH P-256 + HKDF-SHA-256 + AES-256-GCM Ratchet) | **Already Exists** | `static/js/e2ee.js` (616 lines), `static/js/keystore.js`, `clients/tcp_client.py:45-225`, `_validate_e2ee_envelope()` (`app/hub.py:1407`), `tests/test_e2ee.py`, `tests/test_e2ee_vectors.py` | Preserve bit-for-bit (`test_e2ee_vectors.py`) |
| Safety Numbers + QR Verification & Key-Change Warnings | **Already Exists** | `computeSafetyNumber()` (`static/js/e2ee.js:55-94`), `notify_key_changed()` (`app/hub.py:1379`), `#conv-key-warn-banner` (`static/index.html:202-205`) | None |
| Encrypted Key Backup (`PBKDF2` 600k + `AES-GCM`) | **Already Exists** | `GET/DELETE /api/keys/me/backup` (`app/main.py:919-938`), `user_keys.backup_*` (`app/db.py:560-571`), `#e2ee-unlock-modal` (`static/index.html:620-635`) | None |
| Active Sessions Management & Logout All | **Already Exists** | `sessions` table (`app/db.py:490-500`), `GET/DELETE /api/auth/sessions*`, `POST /api/auth/logout-all` (`app/main.py:567-594`) | Add `device_id` / current-session badge enhancement |
| Privacy Controls (`last_seen`, `read_receipts`, `discoverable`, `who_can_message`) & Blocking | **Already Exists** | `user_settings` (`app/db.py:480-488`), `blocks` (`app/db.py:546-553`), `/api/me/settings` (`app/main.py:619-633`), `/api/blocks` (`app/main.py:766-797`) | Add active-status toggle / screenshot or vanish-mode settings if required |
| Multi-Device Simultaneous E2EE Fan-Out | **Partially Exists** | `user_keys` has `device_id TEXT DEFAULT 'primary'` (`app/db.py:563`), **but** `get_active_user_key()` returns only 1 row (`ORDER BY id DESC LIMIT 1`, `app/db.py:4069-4079`) and uploading a new key revokes all prior keys (`app/db.py:4037-4041`). | If blueprint requires multi-device without backup-restore key sharing, support multiple active `(user_id, device_id)` keys and multi-recipient envelopes |
| App Lock / Chat Lock (PIN / Biometric) | **Missing** | No chat lock or app lock state in `user_settings` or frontend | Add client/DB lock option if specified in blueprint |

### UI/UX Tokens & 4-Tab Navigation

| Blueprint Capability | Status | Current Implementation & Exact References | Gap / Target Work |
|---|---|---|---|
| Design System CSS Variables (Dark/Light, Bangla Font, Touch Targets) | **Partially Exists** | `static/css/theme.css:1-85` defines `--bg: #0A0E1A`, `--surface-1: #111827`, `--surface-2: #182033`, `--brand-indigo: #6366F1`, `--brand-cyan: #22D3EE`, `--font-ui`, `--font-bangla` (`Hind Siliguri`), `--font-mono`; `static/css/shell.css` styles `.wa-shell` | Update/alias tokens if blueprint specifies Messenger palette (`#0084FF` / `#006AFF` / mobile bottom nav) while keeping `admin.html` / `dashboard.html` / `lifecycle.html` / `network-lab.html` styling intact |
| 4-Tab Primary Navigation | **Partially Exists** | `static/index.html:97-121` & `static/js/shell.js:1896-1911` implement a 4-button `.slim-rail`: `chats`, `contacts`, `groups`, `settings` (+ hidden `Admin` link) | Re-map or expand `.slim-rail` + responsive mobile bottom nav to blueprint tabs (e.g. `Chats`, `Calls` / `People`, `Stories` / `Channels`, `Settings`), preserving `#rail-admin-link` |

---

## 3. Backward Compatibility Guardrails (MUST NOT BREAK)

1. **Non-Chat HTML Pages & Observability Endpoints (`app/main.py`, `static/`):**
   - `GET /health` (`{"status": "ok"}`, zero DB queries, zero log spam — `tests/test_health.py`)
   - `GET /lifecycle` + `GET /api/events` + `WS /ws/events`
   - `GET /dashboard` + `GET /api/stats` + `WS /ws/stats`
   - `GET /architecture` + `GET /api/layer-info`
   - `GET /network-lab` + `/api/nettools/*` + `/api/lab/*` + `WS /ws/lab` + `WS /ws/nettools`
   - `GET /admin` + `/api/admin/*` + `WS /ws/admin`
   - `GET /api/limits`, `GET /api/files/{file_id}`, `POST /api/files/{file_id}/url`, `GET /files/{file_id}`
2. **Raw TCP Server & CLI Client (`app/tcp_server.py`, `clients/tcp_client.py`):**
   - Port `55555` (`ENABLE_TCP_SERVER=false` on Render, `true` locally) using `LineBuffer` (`\n`-delimited JSON UTF-8).
   - Legacy room commands (`/msg`, `/join`, `/rooms`, `/users`, `/help`, `/admin`, `/enc`) and `chat`/`join`/`leave`/`ping`/`pong`/`hello`/`key`/`auth` messages.
3. **E2EE Cryptographic Interop (`static/js/e2ee.js`, `static/js/keystore.js`, `clients/tcp_client.py`, `app/crypto.py`):**
   - Exact HKDF info strings (`"netchat-dm-v1"`, `"chain:<uid>"`, `"mk"`, `"ck"`), AAD format (`"<convId>:<senderId>:<n>:<clientMsgId>"`), PBKDF2 600,000 iterations, and 12×5-digit Safety Number algorithm verified by `tests/test_e2ee_vectors.py` & `static/tests/e2ee-test.html`.
   - Server RSA-2048 key persistence order: `SERVER_RSA_PRIVATE_KEY` env -> `server_secrets` table -> `keys/server_private.pem`.
4. **Cloud & Hybrid Persistence:**
   - Triple DB routing (`_use_turso()` -> `_use_postgres()` -> local SQLite) in `app/db.py`.
   - Cloud upload routing (`use_cloud_storage()` -> `supabase://` signed 307 redirects, local `uploads/` fallback) in `app/filetransfer.py`.
5. **Single-Worker Render Deployment:**
   - `render.yaml`, `Procfile`, and `Dockerfile` run `--workers 1` because `ChatHub` and `netstats` hold connection state in process memory. All new real-time managers (e.g. call signaling state) must also live inside `ChatHub` (or an in-process manager with `threading.Lock`) and persist durable state in `app/db.py`.
6. **Existing Test Suite (`59` passing tests across `17` `test_*.py` files):**
   - All existing REST routes, status codes, JSON shapes, DB helper signatures, and WS frame `type` names tested in `tests/test_*.py` must remain 100% intact.

---

## 4. Dual / Triple Database Compatibility Rules (`app/db.py`)

Every new table, migration, and query added during the Messenger upgrade **must** obey these rules across **SQLite**, **PostgreSQL (Neon/Supabase)**, and **Turso (libSQL)**:

1. **Unified DDL via `_init_schema(exec_fn, is_postgres)`:**
   - Use `{pk_type}` (`BIGSERIAL PRIMARY KEY` on Postgres, `INTEGER PRIMARY KEY AUTOINCREMENT` on SQLite/Turso) and `{int_type}` (`BIGINT` on Postgres, `INTEGER` on SQLite/Turso).
   - Never write separate `if _use_postgres():` table-creation blocks when `{pk_type}` / `{int_type}` can express both.
2. **Fast Idempotent Migrations:**
   - Add new columns via `_migrate_col(table, column, col_def)` (backed by the single-query `information_schema.columns` cache on Postgres and `PRAGMA table_info` on SQLite/Turso).
   - Run all Postgres DDL inside the single pooled connection/commit in `init_db()` so cold-start latency stays low on Neon/Supabase.
3. **Placeholders & String Matching:**
   - Always use `?` placeholders in SQL strings (converted to `%s` by `_sql()` only for Postgres).
   - **Never** embed `'?'` or literal `%` (like `LIKE '%http://%'`) inside SQL strings; always pass `f"%{term}%"` as a bound parameter (Postgres `psycopg` raises `ProgrammingError` on unescaped `%` in parameterized queries).
   - Use portable `LOWER(col) LIKE LOWER(?)` and `COALESCE(...)`.
4. **Inserting Rows & Reading Generated IDs:**
   - Always branch:
     ```python
     if _use_postgres():
         row = _run_query("INSERT ... RETURNING id", params, fetch="one")
         new_id = int(row["id"])
     else:
         new_id = int(_run_query("INSERT ...", params, fetch="lastrowid") or 0)
     ```
   - `fetch="lastrowid"` works identically on both stdlib `sqlite3` and Turso `libsql_client` (`res.last_insert_rowid`).
5. **Upserts & Booleans & Timestamps:**
   - Use standard `ON CONFLICT(<pk_or_unique_cols>) DO UPDATE SET ... = EXCLUDED....` or `ON CONFLICT(...) DO NOTHING` (never `INSERT OR REPLACE` or `INSERT OR IGNORE`).
   - Store booleans as `INTEGER` (`0`/`1`) and timestamps as Unix epoch seconds (`{int_type}`).
6. **Retry Safety:**
   - Both Turso (`_is_retryable_turso_error`) and Postgres (`psycopg.OperationalError`) retry once automatically on transient transport drops, so queries inside `_run_query()` should remain atomic single statements.

---

## 5. WebSocket & REST Contract Coexistence Mapping

### WebSocket Event Mapping (`app/protocol.py` + `app/hub.py` + `static/js/shell.js`)

Existing tests (`tests/test_messaging.py`, `tests/test_attachments.py`, `tests/test_e2ee.py`, `tests/test_accounts.py`, `tests/test_protocol.py`) and `clients/tcp_client.py` depend on the current `msg_*` wire names. Rather than breaking them, we will adopt an **Alias + Capability Coexistence** model:

1. **Whitelist & Dialect Negotiation:**
   - Add blueprint event types to `KNOWN_TYPES` in `app/protocol.py`: `message:send`, `message:ack`, `message:new`, `message:edit`, `message:edited`, `message:delete`, `message:deleted`, `message:delivered`, `message:read`, `typing:start`, `typing:stop`, `reaction:toggle`, `reaction:update`, `presence:update`, plus calling/story/vanish events (`call:invite`, `call:ringing`, `call:accept`, `call:reject`, `call:offer`, `call:answer`, `call:ice`, `call:end`, `story:new`, `vanish:updated`).
   - `auth` accepts optional `"protocol": "v2"` (default `"v1"` for full backward compatibility).
2. **Inbound Normalization (`ChatHub.handle_message`):**

| Blueprint Inbound Event | Existing NetChat Inbound Event | Internal Handler |
|---|---|---|
| `message:send` | `msg_send` | `_handle_msg_send()` |
| `message:edit` | `msg_edit` | `_handle_msg_edit()` |
| `message:delete` | `msg_delete` | `_handle_msg_delete()` |
| `reaction:toggle` | `msg_react` | `_handle_msg_react()` |
| `message:read` / `message:delivered` | `receipt` (`status="read"`) | `_handle_receipt()` |
| `typing:start` (`on=True`) / `typing:stop` (`on=False`) | `typing` (`on: bool`) | `_handle_typing()` |
| `call:*` | *(new)* | `_handle_call_signal()` |

3. **Outbound Delivery Strategy:**
   - Clients authenticating with default (`v1`) continue receiving exact existing shapes (`msg_ack`, `msg_new`, `msg_edited`, `msg_deleted`, `reaction_update`, `receipt`, `typing`, `presence`).
   - Clients negotiating `protocol: "v2"` (or the upgraded frontend, which handles both via a thin normalizer) receive blueprint event names (`message:ack`, `message:new`, `message:delivered`, `message:read`, `typing:start`/`typing:stop`, `reaction:update`, `presence:update`, `call:*`), while any existing `v1` client (such as `clients/tcp_client.py` or existing pytest WebSocket clients) receives `v1` names seamlessly.

### Existing vs. Planned REST Routes

- **Preserved Existing User REST Routes (`app/main.py`):**
  - Auth & Sessions: `/api/auth/username-available`, `/api/auth/register`, `/api/auth/login`, `/api/auth/logout`, `/api/auth/logout-all`, `/api/auth/me`, `/api/auth/sessions`, `/api/auth/sessions/{id}`
  - Profile & Settings: `/api/me`, `/api/me/change-password`, `/api/me/settings`, `/api/me/invite/regenerate`, `/api/users/search`, `/api/users/by-username/{username}`, `/api/invites/{code}`
  - Contacts & Blocks: `/api/contacts*`, `/api/blocks*`
  - Conversations & Messages: `/api/conversations/dm`, `/api/conversations`, `/api/conversations/{id}/messages`, `/api/conversations/{id}/media`, `/api/conversations/{id}/read`, `/api/conversations/{id}/me`, `/api/messages/{id}/info`
  - E2EE Keys: `/api/keys`, `/api/keys/me/backup`, `/api/keys/{target_user_id}`
  - Groups: `/api/groups*`, `/api/group-invites/*`
  - Files: `/api/limits`, `/api/files/{file_id}/url`, `/api/files/{file_id}`, `/files/{file_id}`
- **New Additive REST Routes to Introduce per Feature Phase:**
  - **Calling:** `GET /api/calls`, `GET /api/calls/ice-servers`
  - **Stories & Notes:** `GET/POST /api/stories`, `POST /api/stories/{id}/view`, `DELETE /api/stories/{id}`, `GET/POST/DELETE /api/notes`
  - **Vanish Mode:** `PATCH /api/conversations/{id}/vanish`
  - **Channels & Communities:** `GET/POST /api/channels`, `POST /api/channels/{id}/subscribe`, `DELETE /api/channels/{id}/subscribe`, `GET/POST /api/communities*`

---

## 6. Recommended Phased Migration Order

1. **Phase 1 — Messenger Design System, 4-Tab Shell & WS v2 Coexistence:** Upgrade `static/css/*`, `static/index.html`, and `static/js/shell.js` to Messenger 4-tab navigation + refreshed bubble/composer styling, plus `protocol.py`/`hub.py` event alias normalization (`message:*`, `typing:start/stop`, `reaction:toggle`, `presence:update`).
2. **Phase 2 — Stories, Notes & Vanish Mode:** Add `stories`, `story_views`, `user_notes`, and `messages.expires_at` / `conversations.vanish_ttl` with background/lazy purge and UI strip + viewer.
3. **Phase 3 — Voice & Video Calling (WebRTC):** Add `calls` / `call_participants` tables, STUN/TURN config, `call:*` WS signaling in `ChatHub`, and `static/js/calls.js` UI.
4. **Phase 4 — Channels, Communities & Multi-Device E2EE:** Add `type='channel'` public broadcast channels, `communities` grouping, and multi-device `(user_id, device_id)` key fan-out without breaking `test_e2ee_vectors.py`.
5. **Phase 5 — Rich Media Polish & Regression Lock:** Optional client-side image compression, mention autocomplete, link previews, and end-to-end tests across SQLite, Turso, and Postgres paths.

---

## 7. Open Blueprint Confirmations (Since `messenger_blueprint.md` Was Not Found)

Because `messenger_blueprint.md` was not present in the repository, please confirm or provide `messenger_blueprint.md` before Phase 1 implementation if you have strict specifications for:
1. Exact **4 tab names/order** (e.g., `Chats`, `Calls`, `People`/`Contacts`, `Stories` vs `Chats`, `Channels`, `Calls`, `Settings` — keeping `#rail-admin-link` accessible for admins).
2. Exact **Messenger color palette / UI tokens** if different from `static/css/theme.css` (e.g., Messenger Blue `#0084FF` / gradient bubbles vs current `--brand-indigo: #6366F1` / `--brand-cyan: #22D3EE`).
3. **WebRTC calling scope:** 1:1 audio/video only or mesh/SFU group calls, and whether a TURN server env var is planned for Render.
4. **Stories/Notes/Vanish defaults:** TTL choices (e.g. 24h for Stories & Notes; Vanish presets such as `off`, `30s`, `5m`, `24h`, `seen`).

---

## 8. Baseline Verification Record

- Command: `.\.venv\Scripts\python.exe -m pytest -v`
- Result: **`59 passed in 49.15s`** across all 17 `tests/test_*.py` files (`test_accounts.py`, `test_admin.py`, `test_attachments.py`, `test_cloud_storage_and_keys.py`, `test_crc.py`, `test_crypto.py`, `test_e2ee.py`, `test_e2ee_vectors.py`, `test_filetransfer.py`, `test_health.py`, `test_hub.py`, `test_messaging.py`, `test_postgres_db.py`, `test_protocol.py`, `test_ratelimit.py`, `test_tcp_integration.py`, `test_turso_db.py`, plus shared helpers `conftest.py`, `fake_client.py`).
