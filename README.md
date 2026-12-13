# NetChat

A real-time chat application connecting browser WebSocket clients (FastAPI) and raw TCP terminal clients to one shared ChatHub to demonstrate core computer networking concepts.

## Setup

### 1. Create a virtual environment

Windows (PowerShell):
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

macOS / Linux:
```bash
python3 -m venv .venv
source .venv/bin/activate
```

### 2. Install requirements

```bash
pip install -r requirements.txt
```

### 3. Configure environment variables

Copy `.env.example` to `.env` and update `ADMIN_PASSWORD` (and any other settings you want to customize):

Windows (PowerShell):
```powershell
Copy-Item .env.example .env
```

macOS / Linux:
```bash
cp .env.example .env
```

## Features

- **Dual-transport ChatHub**: Browser WebSocket clients (`:8000`) and raw Python TCP terminal clients (`:55555`) chat in the same rooms via a `threading.Lock`-protected `ChatHub`.
- **Socket Lifecycle Panel (`/lifecycle`)**: Admin-authenticated live view of `socket()`, `bind()`, `listen()`, `accept()`, `recv()`, `send()`, and `close()` calls, including UTF-8 multi-byte Bangla character counts.
- **JSON Line Protocol & Framing**: Newline-delimited JSON with `LineBuffer` reassembly so split multi-byte UTF-8 characters are never corrupted.
- **Rooms, Private Messages & History**: SQLite-backed room history (last 50 messages on join) and `/msg`, `/join`, `/rooms`, `/users`, `/help`.
- **Admin Moderation**: Constant-time admin auth, server-side permission checks for `/kick`, `/ban`, `/unban`, `/announce`, and SQLite `bans` persistence.
- **Heartbeat & Network Dashboard (`/dashboard`)**: Background ping/pong latency measurement, automatic timeout reaping, per-connection byte/violation counters, and live server logs.
- **RSA-OAEP + AES-256-GCM Encryption**: Per-client key exchange and toggleable end-to-server AES-GCM encryption, with a live Protocol Viewer.
- **CRC32 Error Detection & Token Bucket Rate Limiting**: Checksum verification on messages, token-bucket flow control, and built-in demo tools (`/corrupt`, spam test).
- **Chunked File Transfer**: Base64 chunked uploads with per-chunk CRC32 ACKs, retries, byte-rate limiting, whole-file SHA-256 verification, and `/files/{id}` downloads.
- **TCP/IP Layer Map & Architecture (`/architecture`)**: Interactive 4-layer packet trace panel, typing indicator, dark/light theme, and WebSocket auto-reconnect with exponential backoff.

## How to run

1. Start the FastAPI + TCP server:
   ```powershell
   uvicorn app.main:app --host 0.0.0.0 --port 8000
   ```
2. Open the browser UI at `http://127.0.0.1:8000/` (plus `/lifecycle`, `/dashboard`, and `/architecture`).
3. Connect terminal clients:
   ```powershell
   python clients/tcp_client.py
   ```

## Deployment (Render / Railway + ngrok TCP Demo)

### 1. Cloud Web Deployment (Render or Railway)

Use a single worker because `ChatHub` and active WebSocket/stats registries live in memory:

```bash
uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1
```

Set these environment variables in your host dashboard (never commit secrets):

- `ADMIN_PASSWORD` — strong admin password (required)
- `ENABLE_TCP_SERVER=false` — cloud HTTP hosts only expose the web `$PORT`
- `DB_PATH=netchat.db`
- `KEYS_DIR=keys`

`PORT` is injected by the platform and automatically overrides `WEB_PORT`. On first boot, the app auto-creates `keys/server_private.pem` if missing, and the browser automatically uses `wss://` over `https://` with `location.host`.

> **Free Plan Warnings:**
> - Free instances sleep after inactivity. **Wake the server 5 minutes before your demo** by opening `https://<your-app-url>/health` (should return `{"status":"ok"}`).
> - Free-tier disks are ephemeral and wiped on redeploy, so SQLite (`bans` and `messages`) resets and a new RSA keypair is generated automatically.

### 2. Raw TCP Demo Over the Internet (Laptop + ngrok)

To demonstrate the raw TCP socket server (`:55555`) alongside the browser UI across networks:

1. Start the full server locally on your laptop (with `ENABLE_TCP_SERVER=true`):
   ```powershell
   uvicorn app.main:app --host 0.0.0.0 --port 8000
   ```
2. Expose TCP port `55555` using ngrok:
   ```powershell
   ngrok tcp 55555
   ```
3. Note the forwarding address ngrok prints (for example `0.tcp.ap.ngrok.io:12345`), then connect from any terminal client:
   ```powershell
   python clients/tcp_client.py 0.tcp.ap.ngrok.io 12345
   ```
