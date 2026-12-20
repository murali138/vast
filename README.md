# DrivePool — Interlinked Multi-Gmail Google Drive Dashboard

Pool free storage across multiple Gmail Google Drive accounts into one unified dashboard (for example, **15 GB + 15 GB = 30 GB**, or **3 accounts = 45 GB**).

Zero extra Python packages required — uses pure Python standard library (`http.server`, `sqlite3`, `urllib`).

## Quick Start

Double-click `run_drive_pool.bat` in the workspace root, or run:

```powershell
python -m drive_pool.app --host 127.0.0.1 --port 8095
```

Open **http://127.0.0.1:8095** in your browser.

## Features

- **Unified Storage Aggregation**: Links N Google Drive accounts and combines their quota, used space, free space, and category breakdown in one stacked bar.
- **Smart Auto-Routing Uploads**: Automatically routes each upload using:
  - **Most Free Space** (default)
  - **Fill First** (sequential rollover with configurable reserve buffer)
  - **Balanced** (lowest % used)
  - **Specific Account** (manual override)
- **Auto-Split Large Files Across Accounts**: Files larger than any single account's free space are split into chunks stored in `DrivePool_Chunks` across multiple accounts, shown as **one unified file**, and seamlessly reassembled on download.
- **Unified Search, Filter, Download, Rename, Star, Move/Rebalance & Delete**: Manage files across all linked Gmail Drives from one screen (native Google Docs/Sheets/Slides auto-export to PDF/XLSX/PPTX on download).
- **Instant Demo Sandbox**: Click **Try Demo (2 × 15 GB = 30 GB)** to test everything locally without creating Google Cloud credentials first.

## Connecting Real Gmail Accounts (One-Time Google OAuth Setup)

1. Go to [Google Cloud Console](https://console.cloud.google.com/) and create a project.
2. Enable **Google Drive API**.
3. Configure **OAuth consent screen** → *External* → add each of your Gmail IDs under **Test users**.
4. Create **Credentials → OAuth client ID → Web application**.
5. Add the Authorized redirect URI:
   ```
   http://127.0.0.1:8095/api/oauth/callback
   ```
6. Open DrivePool → **OAuth & Routing Settings** → import your downloaded `client_secret.json` (or paste your Client ID & Secret).
7. Click **+ Connect Gmail** and sign in with Gmail #1, then repeat for Gmail #2, #3, etc.

## Deploying on Render.com (`onrender.com`)

DrivePool is ready to run on Render with automatic `PORT` / `0.0.0.0` binding, HTTPS `X-Forwarded-Proto` OAuth callback detection, and optional HTTP Basic Auth (`DRIVE_POOL_PASSWORD`).

A standalone Blueprint is included at [`drive_pool/render.yaml`](render.yaml) so your existing root [`render.yaml`](../render.yaml) (`squarefeet-crm`) is untouched.

### Manual Web Service Setup (Recommended)
1. Push `drive_pool/` to your GitHub repo (either a new repo for DrivePool, or your existing repo).
2. In [Render Dashboard](https://dashboard.render.com/), click **New + → Web Service** and select your repo.
3. Configure:
   - **Name**: `vastspace` (gives you `https://vastspace.onrender.com`)
   - **Runtime**: `Python 3`
   - **Build Command**: *(leave blank — zero pip dependencies)*
   - **Start Command**: `python -u -m drive_pool.app --no-browser`
   - **Health Check Path**: `/api/health`
4. Add **Environment Variables**:
   - `DRIVE_POOL_PASSWORD` = *(strong password to lock your public dashboard)*
   - `GOOGLE_CLIENT_ID` = *(from Google Cloud Console)*
   - `GOOGLE_CLIENT_SECRET` = *(from Google Cloud Console)*
   - `PUBLIC_BASE_URL` = `https://vastspace.onrender.com` *(optional; Render also sets `RENDER_EXTERNAL_URL` automatically)*
5. In Google Cloud Console → **Credentials → your OAuth Client ID**, add this **Authorized redirect URI**:
   ```
   https://vastspace.onrender.com/api/oauth/callback
   ```

> **Important Render Free Tier Note:** Render's free plan uses an ephemeral filesystem — local SQLite data (`drive_pool/data/drive_pool.db`) and demo files reset when the service restarts/redeploys. Real files uploaded to Google Drive remain safe in your Gmail Drives, but you would need to re-link accounts after a restart unless you attach a Render Persistent Disk and set `DRIVE_POOL_DATA_DIR=/var/data/drivepool`.

## Privacy & Google Policy Note

- Google does not natively merge the 15 GB free quota of separate Gmail accounts into a single Google account. DrivePool aggregates them locally through Google's official Drive API v3.
- OAuth credentials and tokens stay strictly on your PC inside `drive_pool/data/` (gitignored) and are never exposed in API responses or the browser UI.
- The server binds to `127.0.0.1` by default for safe OAuth callbacks.
- Please ensure your usage complies with Google's Terms of Service.

## Running Tests

```powershell
python -m unittest drive_pool.test_drive_pool -v
```
