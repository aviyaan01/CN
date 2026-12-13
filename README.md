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

## How to run

_Coming in later phases._
