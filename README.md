# AutoVid Publisher — Automated Product Video Scheduling & YouTube Publishing Platform

A full-stack web application for managing product projects, multi-angle product images, finished promotional videos, private cloud storage (Cloudflare R2 with local dev fallback), background scheduling, and automated YouTube Data API v3 publishing.

> **Scope Note:** This platform does **not** include a video-generation engine. Users create/render finished product videos using any external tool and upload the finished video files here for storage, preview, scheduling, and automated YouTube publishing.

---

## Architecture & Stack

- **Web Backend & API:** Python 3.14 + FastAPI + Jinja2 + Vanilla JS/CSS (zero Node build required)
- **Database & Migrations:** SQLAlchemy 2.0 + Alembic (SQLite with WAL mode by default; PostgreSQL-ready)
- **Object Storage:** Cloudflare R2 via `boto3` (S3v4 presigned private URLs) with automatic **Local Dev Storage** fallback using HMAC-SHA256 time-limited signed URLs and HTTP `Range` byte-streaming
- **YouTube Integration:** Google OAuth 2.0 (`youtube.upload`, `youtube.readonly`) + YouTube Data API v3 chunked **resumable uploads** (`uploadType=resumable`) + custom thumbnail upload + Fernet-encrypted token storage
- **Background Scheduling & Reliability:** Persistent `publish_jobs` & `publish_attempts` tables, optimistic atomic job locking, stale-lock crash recovery, idempotency guards preventing duplicate YouTube uploads, and exponential backoff on transient failures

---

## Quick Start (Local Development / Demo Mode)

The app runs immediately without Cloudflare R2 or Google Cloud credentials by using **Local Dev Storage** and **Demo Channel Simulation**.

### 1. Create and activate virtual environment

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. Configure environment variables

Copy `.env.example` to `.env`:

```powershell
Copy-Item .env.example .env
```

With the default `.env.example` placeholders:
- `STORAGE_MODE=auto` automatically selects **Local Dev Storage** (`./data/storage`) until real `R2_*` credentials are provided.
- `DEMO_MODE=true` enables connecting a clearly badged **Demo YouTube Channel** for local exploration.
- `EMBEDDED_WORKER=true` runs the background scheduler loop inside the FastAPI process for single-command local development.

### 3. Run database migrations & seed demo data

```powershell
alembic upgrade head
python -m app.seed
```

This creates a ready-to-explore demo account:
- **Email:** `demo@example.com`
- **Password:** `DemoPass123!`

### 4. Start the web server

```powershell
uvicorn app.main:app --reload --port 8000
```

Open `http://localhost:8000` in your browser.

### Optional: Run the Standalone Background Worker

For production (or testing separate worker processes), set `EMBEDDED_WORKER=false` in `.env` and run the worker in a second terminal:

```powershell
python -m app.worker
```

Scheduled jobs are persisted in the database, so they survive server and worker restarts.

---

## Running Tests

```powershell
pytest -v
```

The test suite verifies:
- Protected page redirects, server-side session revocation on logout, CSRF enforcement, sliding-window rate limiting, and strict cross-user authorization isolation (`tests/test_auth_and_authz.py`)
- Multi-angle image validation (Pillow) and video validation via magic-bytes, extension, and size limits (`tests/test_products_and_videos.py`)
- Scheduling, rescheduling, cancellation, worker job claiming, exponential-backoff retries, stale-lock recovery, idempotent duplicate-upload prevention, quota errors, and token revocation (`tests/test_scheduling_and_worker.py`)
- Fernet token encryption at rest, token refresh, `invalid_grant` handling, and YouTube resumable upload protocol (`tests/test_youtube_service.py`)
- Local signed URL generation, HTTP `206 Partial Content` byte-range streaming, signature tampering, expiry, and path traversal checks (`tests/test_storage.py`)

---

## External Accounts & Production Configuration Required

Before deploying to production, you must supply the following external services and credentials in `.env`:

### 1. Application Secrets
- `APP_ENV=production`
- `COOKIE_SECURE=true` (requires HTTPS)
- `DEMO_MODE=false`
- `APP_SECRET_KEY`: long random string (e.g. `python -c "import secrets; print(secrets.token_hex(32))"`)
- `TOKEN_ENCRYPTION_KEY`: 32-byte URL-safe base64 Fernet key (`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`)
- `DATABASE_URL`: PostgreSQL connection string recommended for multi-worker production (e.g. `postgresql+psycopg://user:pass@host:5432/autovid`)

### 2. Cloudflare R2 (Private Object Storage)
1. Create a Cloudflare account and open **R2 Object Storage**.
2. Create a **private** bucket (do **not** enable public bucket access or `r2.dev` public URLs).
3. Create an **R2 API Token** with **Object Read & Write** permissions scoped to that bucket.
4. Set in `.env`:
   - `STORAGE_MODE=r2`
   - `R2_ACCOUNT_ID`
   - `R2_ACCESS_KEY_ID`
   - `R2_SECRET_ACCESS_KEY`
   - `R2_BUCKET_NAME`
5. *(Recommended for browser `<video>` seeking in R2)* Configure a CORS rule on your R2 bucket allowing `GET` and `HEAD` from your `APP_BASE_URL` origin with exposed `Content-Range` and `Accept-Ranges` headers.

### 3. Google Cloud & YouTube Data API v3
1. Open [Google Cloud Console](https://console.cloud.google.com/) and create/select a project.
2. Enable **YouTube Data API v3**.
3. Configure the **OAuth consent screen**:
   - Choose **External** (or Internal for Google Workspace).
   - Add only the least-privilege scopes used by this app:
     - `https://www.googleapis.com/auth/youtube.upload`
     - `https://www.googleapis.com/auth/youtube.readonly`
   - **Verification limits:** While your app is in **Testing** mode, only Google accounts listed under **Test users** (up to 100 users) can connect. Additionally, YouTube restricts videos uploaded by unverified OAuth apps (`youtube.upload`) to **Private** visibility until Google completes its OAuth app verification / YouTube API audit.
4. Create an **OAuth 2.0 Client ID** (`Web application`):
   - Add Authorized Redirect URI: `<APP_BASE_URL>/api/youtube/oauth/callback` (e.g., `http://localhost:8000/api/youtube/oauth/callback` for local testing).
5. Set in `.env`:
   - `GOOGLE_CLIENT_ID`
   - `GOOGLE_CLIENT_SECRET`
   - `GOOGLE_REDIRECT_URI`
6. **API Quota Note:** New Google Cloud projects receive **10,000 quota units/day** by default. Uploading one video uses ~1,600 units (~6 uploads/day) before hitting `quotaExceeded`. Request a quota increase via Google Cloud Console if higher daily volume is needed.

---

## Production Deployment Checklist

1. Provision PostgreSQL and Cloudflare R2 private bucket.
2. Configure `.env` with production secrets (`APP_ENV=production`, `COOKIE_SECURE=true`, `DEMO_MODE=false`, `EMBEDDED_WORKER=false`).
3. Run database migrations: `alembic upgrade head`.
4. Run the web server behind a TLS reverse proxy (Nginx / Caddy / Cloudflare Tunnel):
   ```bash
   uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 2
   ```
5. Run the dedicated background worker as a supervised service (systemd / Docker / Railway worker):
   ```bash
   python -m app.worker
   ```
