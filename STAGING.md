# Staging Environment Guide (NetChat / CN-1)

Use the isolated `staging` branch and Render service (`netchat-staging`) to verify migrations, feature flags, and UI changes before promoting to `main` (production).

## 1. Create the Staging Branch
```bash
git checkout -b staging
git push -u origin staging
```

## 2. Create an Isolated Staging Database (Turso)
Never point `netchat-staging` at your production Turso database.
```bash
turso db create netchat-staging
turso db show netchat-staging --url
turso db tokens create netchat-staging
```

## 3. Configure `netchat-staging` Env Vars on Render
Render Blueprint ([render.yaml](./render.yaml)) defines `netchat-staging` tracking `branch: staging` with `ENVIRONMENT=staging` and `healthCheckPath: /ready`.
Set these `sync: false` secrets specifically for `netchat-staging`:
- `TURSO_DATABASE_URL` — staging Turso URL (separate from prod)
- `TURSO_AUTH_TOKEN` — staging Turso token
- `ADMIN_PASSWORD` — unique staging admin password
- `WEBHOOK_SECRET` — unique staging HMAC signing secret
- `SENTRY_DSN` — optional Sentry DSN (tagged automatically with `environment=staging`)
- `SERVER_RSA_PRIVATE_KEY` — optional separate staging RSA-2048 key
- `FRONTEND_ORIGINS` — staging service URL (if cross-origin)
- `SUPABASE_URL` / `SUPABASE_KEY` — optional staging storage bucket (`netchat-uploads-staging`)

## 4. Health & Readiness Endpoints
- **`GET /health`** — Lightweight liveness check (`{"status": "ok"}`, zero DB queries). Use for external keep-alive pings.
- **`GET /ready`** (or **`GET /health?deep=1`**) — Deep readiness check running `SELECT 1` against the database. Returns HTTP `200` when healthy or HTTP `503` when unreachable so Render can detect failures and restart the container.

## 5. Emergency Kill-Switch via Feature Flags
Toggle flags immediately without redeploying:
- `GET /api/flags` — inspect effective flags (`calls`, `ai`, `gifs`, `stories`, `e2ee_backup`).
- `PATCH /api/admin/flags/{flag_name}` (Admin auth) with `{"enabled": false}` — disables the UI and returns HTTP `503` on gated endpoints immediately.
- Defaults can also be controlled via `FEATURE_CALLS`, `FEATURE_AI`, `FEATURE_GIFS`, `FEATURE_STORIES`, `FEATURE_E2EE_BACKUP`.

## 6. Promotion Workflow
1. Commit/push changes to `staging`.
2. Wait for `netchat-staging` deploy and verify `GET /ready` returns `200` + smoke-test affected features.
3. Merge `staging` → `main` via Pull Request and push.
