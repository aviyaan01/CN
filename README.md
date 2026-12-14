# NetChat

A real-time chat application connecting browser WebSocket clients (FastAPI, port `8000`) and raw Python TCP terminal clients (`socket` + `threading`, port `55555`) to one shared `ChatHub` to visibly demonstrate core computer networking concepts.

## Screenshots

- `[Screenshot placeholder: Browser Chat UI with Encryption, Layer Map & Protocol Viewer]`
- `[Screenshot placeholder: Socket Lifecycle Panel (/lifecycle)]`
- `[Screenshot placeholder: Admin Network Dashboard (/dashboard)]`
- `[Screenshot placeholder: Terminal TCP Client (Bangla UTF-8 + /sendfile)]`

## Features

- **Dual-transport ChatHub**: Browser WebSocket clients (`:8000`) and raw TCP terminal clients (`:55555`) chat in the same rooms via a `threading.Lock`-protected `ChatHub`.
- **Socket Lifecycle Panel (`/lifecycle`)**: Admin-authenticated live view of `socket()`, `bind()`, `listen()`, `accept()`, `recv()`, `send()`, and `close()` calls, including UTF-8 multi-byte character counts (`N characters = M bytes`).
- **JSON Line Protocol & Framing**: Newline-delimited JSON with `LineBuffer` reassembly so split multi-byte Bangla UTF-8 characters are never corrupted across `recv()` calls.
- **Rooms, Private Messages & History**: SQLite-backed room history (last 50 messages on join) and `/msg`, `/join`, `/rooms`, `/users`, `/help`.
- **Admin Moderation**: Constant-time `hmac.compare_digest` admin auth, server-side permission checks for `/kick`, `/ban`, `/unban`, `/announce`, `/bans`, and SQLite `bans` persistence.
- **Heartbeat & Network Dashboard (`/dashboard`)**: Background `ping`/`pong` RTT latency measurement, automatic timeout reaping, per-connection byte/violation counters, and live server logs.
- **RSA-OAEP + AES-256-GCM Encryption**: Per-client RSA-2048 key exchange and toggleable AES-GCM encryption, with a live Protocol Viewer side panel.
- **CRC32 Error Detection & Token Bucket Rate Limiting**: Checksum verification on chat messages, token-bucket flow control, and built-in demo tools (`/corrupt`, browser corrupt & spam test).
- **Chunked File Transfer**: Base64 chunked uploads with per-chunk CRC32 ACKs, retries, byte-rate limiting, whole-file SHA-256 verification, and `/files/{id}` downloads.
- **TCP/IP Layer Map & Architecture (`/architecture`)**: Interactive 4-layer packet trace panel, typing indicator, dark/light theme, and WebSocket auto-reconnect with exponential backoff.

## Architecture

```text
+---------------------------+        +---------------------------+
|   Browser Client (:8000)  |        |  Terminal Client (:55555) |
|  WebSocket + WebCrypto    |        |  Raw TCP socket + threads |
+-------------+-------------+        +-------------+-------------+
              |                                    |
     asyncio.Queue                          LineBuffer + send_lock
              |                                    |
              +-----------------+------------------+
                                |
                                v
               +---------------------------------+
               |   Shared ChatHub (threading.Lock)|
               |  Rooms / Auth / Crypto / Limits |
               +--------+---------------+--------+
                        |               |
                        v               v
             +----------------+  +---------------------+
             | SQLite (db.py) |  | /lifecycle          |
             | bans, messages |  | /dashboard          |
             +----------------+  +---------------------+
```

## Folder Structure

```text
netchat/
  app/
    main.py          # FastAPI app, WebSocket /ws, /lifecycle, /dashboard, /files/{id}, /health
    hub.py           # Shared thread-safe ChatHub, rooms, commands, heartbeat, encryption routing
    tcp_server.py    # Raw AF_INET SOCK_STREAM TCP server with daemon threads & event logging
    protocol.py      # JSON line build/parse, LineBuffer framing, CRC32 helper
    crypto.py        # RSA-2048 OAEP key exchange & AES-256-GCM helpers
    filetransfer.py  # Chunked upload staging, CRC32 ACKs, SHA-256 verification
    ratelimit.py     # TokenBucket rate limiter
    db.py            # Thread-safe SQLite bans and messages persistence
    config.py        # .env loader and typed configuration constants
    netstats.py      # Per-connection byte, latency, and violation registry
    events.py        # Socket lifecycle event ring buffer and application log
  static/
    index.html       # Browser chat UI
    lifecycle.html   # Socket lifecycle panel
    dashboard.html   # Admin network dashboard
    architecture.html# System architecture diagram
    app.js, lifecycle.js, dashboard.js, style.css
  clients/
    tcp_client.py    # Raw TCP terminal client
  tests/             # Pytest unit/integration tests and fake_client.py
  uploads/           # Uploaded files (gitignored)
  keys/              # RSA private key (gitignored, auto-created on first run)
  docs/wireshark/    # Wireshark captures/notes
  .env.example, requirements.txt, requirements-dev.txt, Procfile, render.yaml, Dockerfile
```

## How to Run

### 1. Create a virtual environment and install dependencies

Windows (PowerShell):
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

macOS / Linux:
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure `.env`

```powershell
Copy-Item .env.example .env
```
Edit `.env` and set a strong `ADMIN_PASSWORD`.

### 3. Start the server

```powershell
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### 4. Open clients

- Browser Chat: `http://127.0.0.1:8000/`
- Socket Lifecycle Panel: `http://127.0.0.1:8000/lifecycle`
- Admin Network Dashboard: `http://127.0.0.1:8000/dashboard`
- Architecture Diagram: `http://127.0.0.1:8000/architecture`
- Terminal Client:
  ```powershell
  python clients/tcp_client.py
  ```

## Message Protocol

Every message is a single-line JSON object terminated with `"\n"` and encoded in UTF-8:

| Type | Direction | Purpose |
|------|-----------|---------|
| `hello` | Server &rarr; Client | Sends server RSA-2048 public key PEM after join |
| `key` | Client &harr; Server | Client sends RSA-OAEP encrypted 32-byte AES key |
| `join` | Client &harr; Server | Initial nickname registration or room switch |
| `leave` | Client &harr; Server | Room/server departure notification |
| `chat` | Bidirectional | Room or private chat message (supports `enc`, `crc`, `history`) |
| `auth` | Client &rarr; Server | Admin password authentication |
| `cmd` | Bidirectional | Moderation (`kick`, `ban`, `unban`, `announce`, `bans`), `encryption`, `typing` |
| `file_start` | Client &rarr; Server | Starts a chunked file upload (`name`, `size`, `chunk_size`) |
| `file_chunk` | Client &rarr; Server | Sends base64 chunk with `seq` and raw-byte `crc` |
| `file_ack` | Server &rarr; Client | Per-chunk ACK (`ok: true/false`) |
| `file_end` | Client &rarr; Server | Completes upload with whole-file `sha256` |
| `error` | Server &rarr; Client | Protocol, auth, permission, CRC, or rate-limit error |
| `users` | Server &rarr; Client | Current room user list |
| `ping` | Bidirectional | Heartbeat probe with `id` and `ts` |
| `pong` | Bidirectional | Heartbeat reply for RTT latency measurement |

## Networking Concepts Map

| Concept | Where It Is Demonstrated |
|---------|--------------------------|
| TCP sockets (`socket`, `bind`, `listen`, `accept`, `recv`, `sendall`, `close`) | `app/tcp_server.py`, `clients/tcp_client.py`, `/lifecycle` |
| `AF_INET`, `SOCK_STREAM`, `SO_REUSEADDR`, `BACKLOG` | `app/tcp_server.py`, `GET /api/server-info`, `/lifecycle` |
| UTF-8 multi-byte encoding (Bangla & emoji) | `app/protocol.py`, `/lifecycle` (`N characters = M bytes`) |
| Stream framing (`LineBuffer` on `\n`) | `app/protocol.py`, `tests/test_protocol.py`, `tests/test_tcp_integration.py` |
| OS Threads vs `asyncio` bridging | `app/tcp_server.py` (threads) + `app/main.py` (`loop.call_soon_threadsafe` + `asyncio.Queue`) |
| Heartbeat & timeout reaping | `app/hub.py` (`start_heartbeat`), `app/netstats.py`, `/dashboard` |
| Error detection (CRC32 & SHA-256) | `app/protocol.py`, `app/filetransfer.py`, `/corrupt`, Demo tools |
| Hybrid encryption (RSA-OAEP + AES-256-GCM) | `app/crypto.py`, `static/app.js` (WebCrypto), Protocol Viewer |
| Flow control (Token Bucket) | `app/ratelimit.py`, `app/filetransfer.py` (byte rate), `/dashboard` (`Violations`) |
| Server-side authorization | `app/hub.py`, `tests/fake_client.py`, `/api/admin/login` |

## Running Tests

Install dev dependencies and run `pytest`:

```powershell
pip install -r requirements-dev.txt
pytest -v
```

To run the unauthenticated admin attack demo against a running server:

```powershell
python tests/fake_client.py
```

## Deployment (Neon + Render + Vercel + ngrok TCP Demo)

Vercel hosts **only** the static frontend (`static/`), Render runs the FastAPI backend (`--workers 1` for in-memory `ChatHub` + `/ws`), and Neon provides managed PostgreSQL (`bans` and `messages` tables).

### Step-by-Step Deployment Order

1. **Create a Neon Postgres project**:
   - Create a project on Neon and copy the **pooled** connection string with `?sslmode=require` (e.g. `postgresql://user:pass@ep-...-pooler.../neondb?sslmode=require`).
2. **Deploy the Backend on Render** (using [render.yaml](file:///c:/Users/ASUS/Desktop/CN/render.yaml)):
   - Create a new Web Service from your GitHub repo (`uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1`).
   - Set `DATABASE_URL` (from Step 1) and `ADMIN_PASSWORD`.
   - Note your Render URL (e.g. `https://netchat.onrender.com`).
3. **Deploy the Static Frontend on Vercel** (using [vercel.json](file:///c:/Users/ASUS/Desktop/CN/vercel.json)):
   - Import the repo on Vercel (it runs `node scripts/build-config.js` and serves `static/`).
   - Set `BACKEND_URL` to your Render URL from Step 2 (e.g. `https://netchat.onrender.com`).
   - Note your Vercel URL (e.g. `https://thisischat.vercel.app`).
4. **Lock down CORS & WebSocket Origins on Render**:
   - Set `FRONTEND_ORIGINS` on Render to your Vercel URL (`https://thisischat.vercel.app`) and redeploy Render.

### Environment Variables

| Service | Variable | Secret? | Value / Purpose |
|---------|----------|---------|-----------------|
| Render | `DATABASE_URL` | Yes | Neon pooled Postgres URL with `sslmode=require` |
| Render | `ADMIN_PASSWORD` | Yes | Admin password for `/admin`, `/lifecycle`, `/dashboard` |
| Render | `FRONTEND_ORIGINS` | No | Comma-separated Vercel URL(s), e.g. `https://thisischat.vercel.app` |
| Render | `ENABLE_TCP_SERVER` | No | `false` (Render only exposes HTTP `$PORT`) |
| Render | `ENABLE_NETWORK_TOOLS` | No | `false` (recommended in public cloud) |
| Render | `ENABLE_LAB` | No | `false` (recommended in public cloud) |
| Render | `PYTHON_VERSION` | No | `3.12.8` |
| Vercel | `BACKEND_URL` | No | Your Render backend URL, e.g. `https://netchat.onrender.com` |

> **Free Plan Warnings:**
> - **Render sleeps after inactivity**: open `https://<your-render-url>/health` **5 minutes before your demo** (it should return `{"status":"ok","db":"ok"}`).
> - **Neon free compute suspends when idle**: the first query after idle may take 1–2 seconds while Neon wakes up (`ConnectionPool.check_connection` + automatic retry handle this).
> - **Ephemeral disk on Render**: `keys/server_private.pem` is auto-created on startup, and uploaded files in `uploads/` are wiped on redeploy.

### Raw TCP Demo Over the Internet (Laptop + ngrok)

1. Start the full server locally on your laptop (with `ENABLE_TCP_SERVER=true` and `DATABASE_URL` empty for local SQLite, or set to Neon):
   ```powershell
   uvicorn app.main:app --host 0.0.0.0 --port 8000
   ```
2. Expose TCP port `55555` using ngrok:
   ```powershell
   ngrok tcp 55555
   ```
3. Connect from any terminal client using the forwarding host and port printed by ngrok:
   ```powershell
   python clients/tcp_client.py <ngrok-host> <ngrok-port>
   ```

## Known Limitations

- `listen(BACKLOG)` is configured from `.env` (`BACKLOG=5`), but queue saturation is not demonstrated live because `accept()` immediately hands connections to daemon threads and localhost connections do not fill the SYN/accept backlog.
- WebSocket sockets are managed internally by `uvicorn` / Starlette, so the `/lifecycle` panel displays raw TCP server socket calls (`socket`, `bind`, `listen`, `accept`, `recv`, `send`, `close`) only.
- **Database Migration Note (Phase 14B):** The legacy room-based `messages` table was replaced by the conversation-scoped `messages` table (`conversations`, `conversation_members`, `messages`, `message_receipts`). On startup, `init_db()` automatically drops any legacy `messages` table lacking `conversation_id` and creates the new schema + default `Lobby` group.

## Admin Panel

Open `/admin` to access the role-based administration and moderation console (protected by `ADMIN_PASSWORD` and optional `MOD_PASSWORD`, with 8-hour tokens and automatic IP lockout after 5 failed login attempts in 10 minutes).

### Roles & Permissions

| Role | Allowed Actions |
|------|-----------------|
| **Moderator** (`MOD_PASSWORD`) | View overview, live users, rooms, messages, files; kick, mute, unmute, warn, and message users; soft-delete messages; resolve or dismiss user reports. |
| **Admin** (`ADMIN_PASSWORD`) | Everything a Moderator can do, plus: ban/unban (permanent or timed), create/lock/delete/clear rooms, manage word filter (English & Bangla), send/unpin announcements, delete uploaded files, edit live runtime settings, view/export the immutable audit log, and run Danger Zone actions. |

### Runtime Settings (Applied Live Without Restart)

| Setting | Valid Range / Type | Description |
|---------|--------------------|-------------|
| `rate_limit_per_sec` | `1–50` (int) | Sustained chat messages per second per client |
| `rate_burst` | `1–100` (int) | Token-bucket burst capacity |
| `max_message_length` | `50–2000` (int) | Maximum characters per chat message |
| `max_file_size_mb` | `1–50` (int) | Maximum upload size per file in MB |
| `maintenance_mode` | `true` / `false` | Refuses new non-admin joins |
| `global_read_only` | `true` / `false` | Prevents non-admins from sending chat messages |
| `require_encryption` | `true` / `false` | Requires AES-GCM encryption for non-admin chat |
| `welcome_message` | `0–200` chars (string) | System welcome message sent on join |
| `heartbeat_timeout` | `10–120` (int, sec) | Disconnect idle clients after N seconds |
| `auto_join_lobby` | `true` / `false` | Automatically add new accounts to Lobby |
| `edit_window_minutes` | `1–2880` (int, min) | Window after send during which a user can edit (default `15`) |
| `delete_for_everyone_window_minutes` | `1–2880` (int, min) | Window after send for delete-for-everyone (default `60`) |
| `max_group_members` | `2–500` (int) | Maximum members per group (default `50`) |

## Accounts & Messaging System (Phase 14)

### Account System Overview
- **Passwords:** Hashed with `argon2-cffi` (salted `hashlib.scrypt` fallback). Rules: 8–72 chars, cannot match username, common passwords rejected.
- **Sessions & Tokens:** `POST /api/auth/register` and `POST /api/auth/login` issue 32-byte URL-safe tokens (`Authorization: Bearer <token>`), stored only as SHA-256 hashes in `sessions` (30-day TTL). Multiple concurrent tabs/devices are keyed by `user_id`.
- **Admin Bootstrap:** Set `ADMIN_USERNAME` and `ADMIN_BOOTSTRAP=true` in `.env` to grant `admin` role when that username registers.
- **Migration Note:** In development, any legacy room-based `messages` table is automatically dropped on startup and replaced by `conversations`, `conversation_members`, `messages`, `message_receipts`, `contacts`, and `blocks` with a default **Lobby** group.

### Protocol Additions (Phase 14)

| Type | Direction | Purpose |
|------|-----------|---------|
| `login` | Client -> Server | TCP login (`username`, AES-encrypted `password`, `enc: true`) |
| `auth` | Client -> Server | WebSocket/TCP first-message token auth (`{"type":"auth","token":"..."}`) |
| `ready` | Server -> Client | Auth succeeded; returns public `user` object |
| `msg_send` | Client -> Server | Send message (`conversation_id`, `client_msg_id`, `text`, optional `reply_to`) |
| `msg_new` | Server -> Client | Deliver new or offline-queued message to conversation members |
| `msg_ack` | Server -> Client | Idempotent acknowledgement (`client_msg_id`, `id`, `ts`, `status`) |
| `receipt` | Both | `delivered` / `read` receipt updates |
| `presence` | Server -> Client | Online/offline + `last_seen` updates |
| `typing` | Both | Throttled (1/2s) typing indicator per conversation |
| `msg_edit` / `msg_edited` | Both | Edit text message within `edit_window_minutes` |
| `msg_delete` / `msg_deleted` | Both | Delete for me (`scope:"me"`) or everyone (`scope:"all"`) |
| `msg_react` / `reaction_update` | Both | Toggle one of 6 allowed emoji reactions (`👍 ❤️ 😂 😮 😢 🙏`) |

### Delivery Tick Rules

| Status | Icon | DM Rule | Group Rule |
|--------|------|---------|------------|
| `sent` | Single grey tick | Saved in DB; recipient offline (or blocked sender) | Saved in DB; not all members received yet |
| `delivered` | Double grey ticks | Recipient has an active session that received `msg_new` | Every current member (except sender) received `msg_new` |
| `read` | Double blue ticks | Recipient read up to `id` and both sides have `read_receipts` on | Every member read up to `id` (respecting `read_receipts`) |

### Privacy Rules
- **Discovery:** Users with `discoverable = false` are excluded from `/api/users/search` and can only be added via invite link/QR (`#/invite/CODE`).
- **Messaging:** `who_can_message = "contacts"` restricts new DMs to users in the recipient's contacts.
- **Mutual Last Seen:** Hiding `last_seen_visibility = "nobody"` also hides others' online/last-seen status from you.
- **Blocking:** Blocked users cannot start DMs; messages sent in existing DMs are silently kept at a single `sent` tick; group messages from blocked users collapse to `"Blocked user message, tap to show"`.
- **Private Nicknames:** Contact nicknames are stored per owner and never sent to the contact.

### Updated Networking Demo Story
1. Connect a terminal TCP client (`python clients/tcp_client.py`): it receives `hello` (RSA-2048 public key), sends `key` (RSA-OAEP wrapped AES-256 key), and sends `login` with the password **AES-GCM encrypted** (`enc: true`).
2. Send a message from Browser A while Browser B is offline: Browser A sees a **single grey tick (`sent`)**.
3. Log in Browser B: the server pushes the queued message in batches of 200, writes `delivered_at`, and Browser A's tick **upgrades live to double grey ticks (`delivered`)**, then **blue ticks (`read`)** when Browser B opens the chat.

### Phase 14 Screenshots (Placeholders)
- `docs/screenshots/auth-and-shell.png` — Auth card & 3-pane WhatsApp-style chat shell
- `docs/screenshots/ticks-and-actions.png` — Delivery ticks, replies, reactions & edit/delete dialog
- `docs/screenshots/qr-and-groups.png` — Invite QR modal, scanner & 3-step Create Group wizard


---

## End-to-End Encryption for Direct Messages (Phase B — Layer 2)

NetChat uses **two layers of encryption**:
1. **Layer 1 (Transport):** WSS/TLS in the browser, and RSA-OAEP + AES-256-GCM on raw TCP sockets. This protects packets in transit, but the server decrypts Layer 1.
2. **Layer 2 (DM E2EE):** Direct messages are encrypted on the sender's device and decrypted only on the receiver's device. The server and database **only ever store ciphertext** (`messages.text` is `NULL`, `messages.envelope` holds the JSON envelope).

### How it works (step by step)
- **Identity Key:** Each user generates an **ECDH P-256** key pair on their device. The public key (SPKI) is uploaded to `PUT /api/keys`. In the browser, the private key is backed up encrypted with **PBKDF2-SHA-256 (600,000 iterations) + AES-256-GCM** using the user's password, then stored **non-extractable in IndexedDB** (never in `localStorage`).
- **Session Root Key:** Both DM users compute the same shared secret `ECDH(my_private, their_public)` and derive:
  - `root = HKDF-SHA-256(shared, salt="minUserId:maxUserId", info="netchat-dm-v1")`
  - Two independent directional chains: `chainKey_0 = HKDF-SHA-256(root, salt="", info="chain:<senderId>")`.
- **Per-Message Ratchet-Lite:** For every message `n`, the sender derives:
  - `messageKey_n = HKDF-SHA-256(chainKey_n, info="mk")`
  - `chainKey_{n+1} = HKDF-SHA-256(chainKey_n, info="ck")`
  - Old `chainKey_n` and `messageKey_n` are deleted immediately after use (providing forward secrecy for already-deleted keys within a session).
- **Authenticated Encryption & Replay Protection:** Each message is encrypted with **AES-256-GCM** using a fresh random **96-bit nonce** and **AAD** = `conversation_id:sender_id:n:client_msg_id` so ciphertext cannot be replayed or moved to another chat.
- **Out-of-Order Delivery:** The envelope carries `n`. Up to 100 skipped message keys can be cached and consumed once; larger gaps require a session reset.
- **Safety Number:** `SHA-256` of the two sorted SPKI public keys formatted as **12 groups of 5 digits** (plus a scannable QR code) to verify there is no MITM attack.

### Honest Security Limitations
- This is a **ratchet-lite** design for educational clarity, **not** the full Signal Double Ratchet.
- The identity key is static per device and there is **no DH ratchet / post-compromise security** (if a device's current chain key is stolen, future messages in that session could be derived until keys are reset).
- Group chats and the public Lobby are not E2EE in Phase B (planned for Phase C).
- To verify that the database only stores ciphertext for DMs, run:
  ```powershell
  python tools/show_db_messages.py
  ```
