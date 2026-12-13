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
